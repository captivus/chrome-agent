"""Verify the release sdist uses the POSIX pax tar format required by PyPI."""

import argparse
import sys
import tarfile


PAX_SDIST_TYPES = {
    tarfile.REGTYPE,
    tarfile.AREGTYPE,
    tarfile.LNKTYPE,
    tarfile.SYMTYPE,
    tarfile.DIRTYPE,
    tarfile.XHDTYPE,
    tarfile.XGLTYPE,
}


def check_sdist(path):
    block_size = tarfile.BLOCKSIZE
    with tarfile.open(path, "r:gz") as archive:
        offset = 0
        for member in archive:
            if member.issparse():
                raise ValueError(f"{member.name!r} is a sparse tar member")
            # TarFile.format selects a write format. Inspect the physical
            # headers between the previous payload and this member's data.
            archive.fileobj.seek(offset)
            while archive.fileobj.tell() < member.offset_data:
                header = archive.fileobj.read(block_size)
                identity, entry_type = header[257:265], header[156:157]
                if identity != tarfile.POSIX_MAGIC or entry_type not in PAX_SDIST_TYPES:
                    raise ValueError(f"{member.name!r} has a tar header disallowed in a pax sdist")
                if archive.fileobj.tell() < member.offset_data:
                    extension = tarfile.TarInfo.frombuf(header, "utf-8", "strict")
                    padding = -extension.size % block_size
                    archive.fileobj.seek(extension.size + padding, 1)
            offset = archive.offset
        if not offset:
            raise ValueError("empty source distribution")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("sdist")
    args = parser.parse_args()
    try:
        check_sdist(args.sdist)
    except (OSError, ValueError, tarfile.TarError) as exc:
        sys.exit(f"{args.sdist}: {exc}")
    print(f"{args.sdist}: pax tar headers verified")
