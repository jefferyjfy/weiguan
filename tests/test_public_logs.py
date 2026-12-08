from io import BytesIO
from zipfile import ZipFile

import pytest

from guanwei.ingestion.public_logs import chunk_span, python_cases
from guanwei.interfaces.ci_examples import clean


def test_xml_chunk_maps_to_original_lines_and_skips_blank_ranking_candidates():
    member = "Python/example@project/failed/42.log"
    xml = (f"<Examples><Example><Log>{member}</Log><Chunk>failure[0m\n\n"
           "use target>  retry</Chunk></Example></Examples>")
    with ZipFile(BytesIO(), "w") as archive:
        archive.writestr("LogChunks/logs/" + member,
                         "setup\r\nfailure\x1b[0m\r\n\r\nuse <target> & retry\r\nend")
        archive.writestr("LogChunks/build-failure-reason/Python/example@project.xml", xml)
        case, = python_cases(archive)
    assert (case["id"], case["repo"], case["split"]) == (42, "example/project", "test")
    assert case["source_chunk_lines"] == [2, 4]
    assert case["evidence"] == [3, 5]
    log, _ = clean(case["steps"])
    assert log.splitlines()[4] == "use <target> & retry"


@pytest.mark.parametrize(("log", "chunk"), [
    ("error\nnoise\nerror", "error"),
    ("first\nnoise\nlast", "first\nlast"),
    ("a and b", "a <and b"),
    ("only line", ""),
])
def test_refuses_ambiguous_missing_or_noncontiguous_annotations(log, chunk):
    with pytest.raises(ValueError):
        chunk_span(log, chunk)
