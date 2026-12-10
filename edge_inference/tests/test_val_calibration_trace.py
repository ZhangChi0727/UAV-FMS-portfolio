from pathlib import Path
import sys

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from edge_inference.scripts.export_val_calibration_trace import CLASSES, admitted


def mini():
    manifest = dict(classes=CLASSES, splits={}, images={})
    for index, split in enumerate(("train", "val", "test")):
        name = f"image_{index}.jpg"
        manifest["splits"][split] = {"files": [name]}
        manifest["images"][name] = dict(filename=name, split=split,
                                        image_sha256=str(index)*64, source_image_sha256=str(index+3)*64)
    return manifest


def test_admits_only_val_and_rejects_split_overlap_after_normalization():
    manifest = mini()
    assert admitted(manifest, (1, 1, 1)) == ("image_1.jpg",)
    manifest["images"]["image_1.jpg"]["source_image_sha256"] = manifest["images"]["image_2.jpg"]["image_sha256"]
    with pytest.raises(ValueError, match="overlap"):
        admitted(manifest, (1, 1, 1))


def test_val_path_cannot_escape_or_switch_splits():
    manifest = mini()
    manifest["splits"]["val"]["files"] = ["../test/image_2.jpg"]
    with pytest.raises(ValueError, match="invalid filename"):
        admitted(manifest, (1, 1, 1))
    manifest["splits"]["val"]["files"] = ["image_2.jpg"]
    with pytest.raises(ValueError, match="membership"):
        admitted(manifest, (1, 1, 1))
