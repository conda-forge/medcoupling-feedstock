"""ParaMEDMEM on 2 ranks: exchanges ids and fields between the ranks and checks
every value that arrives.

Every rank owns meshes whose cells the other rank needs, and global ids that do not
fit in 32 bits, so a wrong MPI datatype for the 64-bit ids does not go unnoticed.
"""

import sys
import tempfile
import traceback
from pathlib import Path

import numpy as np
from mpi4py import MPI

import medcoupling as mc

comm = MPI.COMM_WORLD
rank = comm.rank
other = 1 - rank

BIG = 2**40  # offset of the global ids
N = 20  # cells per direction of the finest mesh
NCOMP = 3


def to_array(ids):
    # Through numpy, because from and to Python lists the bindings convert through a
    # C long, which is 32-bit on Windows
    return mc.DataArrayInt64(np.array(ids, dtype=np.int64))


def to_list(array):
    return array.toNumPyArray().tolist()


def grid(nx, ny, x0=0.0, x1=1.0):
    """nx * ny quadrangles on [x0, x1] x [0, 1]"""
    mesh = mc.MEDCouplingCMesh("grid")
    xs = mc.DataArrayDouble([x0 + (x1 - x0) * i / nx for i in range(nx + 1)])
    ys = mc.DataArrayDouble([i / ny for i in range(ny + 1)])
    mesh.setCoords(xs, ys)
    return mesh.buildUnstructured()


def value(x, y, comp):
    """Linear, so the mean over a cell is the value at its centre"""
    return (comp + 1) * (3.0 * x - 2.0 * y) + 10.0 * comp + 1.0


def expected(mesh):
    return [value(x, y, c) for x, y in mesh.computeCellCenterOfMass().getValuesAsTuple() for c in range(NCOMP)]


def make_field(mesh, values=None):
    field = mc.MEDCouplingFieldDouble(mc.ON_CELLS, mc.ONE_TIME)
    field.setName("field")
    field.setMesh(mesh)
    field.setNature(mc.IntensiveMaximum)
    if values is None:
        values = [-1.0e30] * (mesh.getNumberOfCells() * NCOMP)
    field.setArray(mc.DataArrayDouble(values, mesh.getNumberOfCells(), NCOMP))
    return field


def check_field(field, factor=1.0):
    got = field.getArray().getValues()
    want = [factor * v for v in expected(field.getMesh())]
    assert len(got) == len(want) > 0
    for g, w in zip(got, want):
        assert abs(g - w) < 1e-10, (g, w)


def test_ids():
    """64-bit ids through allgather and alltoall"""
    assert mc.MEDCouplingUse64BitIDs()
    ci = mc.CommInterface()

    def ids(sender, receiver):
        return [BIG * (sender + 1) + 7 * i + receiver for i in range(5 + sender + 2 * receiver)]

    gathered = ci.allGatherArrays(to_array(ids(rank, 0)))
    assert [to_list(a) for a in gathered] == [ids(r, 0) for r in range(2)]

    received = ci.allToAllArrays([to_array(ids(rank, r)) for r in range(2)])
    assert [to_list(a) for a in received] == [ids(r, rank) for r in range(2)]


def test_redistribute():
    """ParaUMesh: each rank owns the even or odd cells, and asks for a half of the mesh"""
    full = grid(N, N)
    ncells = full.getNumberOfCells()
    owned = list(range(rank, ncells, 2))
    part = full[owned]
    nodes = part.zipCoordsTraducer()  # old -> new
    nodes = nodes.invertArrayO2N2N2O(part.getNumberOfNodes())
    pmesh = mc.ParaUMesh(part, to_array([BIG + i for i in owned]), to_array([BIG + i for i in to_list(nodes)]))

    half = ncells // 2
    wanted = [BIG + i for i in range(rank * half, (rank + 1) * half)]
    result = pmesh.redistributeCells(to_array(wanted))
    cell_ids = to_list(result.getGlobalCellIds())
    assert sorted(cell_ids) == wanted

    # The cells have to be where the full mesh has them
    centres = full.computeCellCenterOfMass().getValuesAsTuple()
    got = result.getMesh().computeCellCenterOfMass().getValuesAsTuple()
    for gid, centre in zip(cell_ids, got):
        assert max(abs(a - b) for a, b in zip(centre, centres[gid - BIG])) < 1e-12


def test_para_mesh():
    """Global numbering given to ParaMESH as DataArrayInt64"""
    group = mc.MPIProcessorGroup(mc.CommInterface(), [0, 1])
    mesh = grid(4, 3, float(rank), float(rank + 1))
    pmesh = mc.ParaMESH(mesh, group, "mesh")
    ids = [BIG + 12 * rank + i for i in range(mesh.getNumberOfCells())]
    pmesh.setCellGlobal(to_array(ids))
    assert to_list(pmesh.getGlobalNumberingCellDA()) == ids
    pmesh.release()
    group.release()


def test_interp_kernel_dec():
    """Source on rank 0, target on rank 1, then back. The source mesh is 4 times finer."""
    duplicate = comm.Dup()
    for dec in (
        mc.InterpKernelDEC([0], [1]),
        mc.InterpKernelDEC.New([0], [1], duplicate),
    ):
        fine, coarse = grid(N, N), grid(N // 4, N // 4)
        field = make_field(fine, expected(fine)) if rank == 0 else make_field(coarse)
        dec.attachLocalField(field)
        dec.synchronize()
        if rank == 0:
            dec.sendData()
            # What comes back is constant over the 4 x 4 fine cells of each coarse one
            dec.recvData()
            means = make_field(coarse, expected(coarse))
            centres = fine.computeCellCenterOfMass()
            got = field.getArray().getValuesAsTuple()
            want = means.getValueOnMulti(centres).getValuesAsTuple()
            assert len(got) == N * N
            for g, w in zip(got, want):
                assert max(abs(2.0 * a - b) for a, b in zip(w, g)) < 1e-10, (g, w)
        else:
            dec.recvData()
            check_field(field)
            field.getArray()[:] *= 2.0
            dec.sendData()
        dec.release()
    duplicate.Free()


def test_overlap_dec():
    """Both ranks have source and target cells: the source is cut in x, the target is
    shifted by half a domain, so each rank needs data of both ranks."""
    for algo in range(3):
        dec = mc.OverlapDEC([0, 1])
        dec.setWorkSharingAlgo(algo)
        source = grid(N, N, float(rank), float(rank + 1))
        # [0.5, 1.5] on rank 0 overlaps both sources; [0, 2] on rank 1 covers both
        target = grid(N // 4, N // 4, 0.5, 1.5) if rank == 0 else grid(N // 2, N // 4, 0.0, 2.0)
        source_field = make_field(source, expected(source))
        target_field = make_field(target)
        dec.attachSourceLocalField(source_field)
        dec.attachTargetLocalField(target_field)
        dec.synchronize()
        dec.sendRecvData()
        check_field(target_field)
        # Same meshes, new values
        array = source_field.getArray()
        array *= 2.0
        dec.sendRecvData()
        check_field(target_field, 2.0)
        dec.release()


def test_med_file():
    """Write a MED file on one rank and read it on the other (MEDLoader, 64-bit ids)"""
    tmp = tempfile.TemporaryDirectory() if rank == 0 else None
    path = comm.bcast(str(Path(tmp.name) / "field.med") if tmp else None)
    mesh = grid(N, N)
    if rank == 0:
        mc.WriteField(path, make_field(mesh, expected(mesh)), True)
    comm.Barrier()
    if rank == 1:
        check_field(mc.ReadField(path))
    comm.Barrier()
    if tmp:
        tmp.cleanup()


if __name__ == "__main__":
    try:
        assert comm.size == 2, "the test needs exactly 2 ranks"
        assert mc.HasParallelInterpolatorExt()
        for test in (
            test_ids,
            test_redistribute,
            test_para_mesh,
            test_interp_kernel_dec,
            test_overlap_dec,
            test_med_file,
        ):
            test()
            comm.Barrier()
            print(f"rank {rank}: {test.__name__} PASSED", flush=True)
    except BaseException:
        # Without the abort the other rank would wait forever
        traceback.print_exc()
        sys.stderr.flush()
        comm.Abort(1)
