"""Prepare an R2000 DXF for conversion by LibreDWG."""

from collections import Counter
import re
import sys

import ezdxf
from ezdxf.addons import Importer


def prepare(source, destination):
    original = ezdxf.readfile(source)
    prepared = ezdxf.new("R2000")
    prepared.encoding = "cp1251"

    importer = Importer(original, prepared)
    importer.import_modelspace()
    importer.finalize()

    before = Counter((e.dxftype(), e.dxf.layer) for e in original.modelspace())
    after = Counter((e.dxftype(), e.dxf.layer) for e in prepared.modelspace())
    if before != after:
        raise ValueError("Preparing DWG input changed the modelspace entity counts")

    for entity in prepared.modelspace().query("TEXT"):
        entity.dxf.text = re.sub(
            r"\\U\+([0-9A-Fa-f]{4})",
            lambda match: chr(int(match.group(1), 16)),
            entity.dxf.text,
        )

    audit = prepared.audit()
    if audit.errors:
        raise ValueError(f"Prepared DXF has {len(audit.errors)} audit errors")
    prepared.saveas(destination, encoding="cp1251")


if __name__ == "__main__":
    prepare(*sys.argv[1:])
