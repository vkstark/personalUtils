"""
Regression tests for DataConvert: every case here gave a wrong result before.
"""
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from tools.DataConvert.data_convert import DataConverter

SCRIPT = Path(__file__).parent.parent / "tools" / "DataConvert" / "data_convert.py"


def run(cwd, *args):
    """Run the CLI in cwd"""
    return subprocess.run([sys.executable, str(SCRIPT), "--no-color", *args], cwd=cwd,
                          capture_output=True, text=True, encoding="utf-8",
                          env={**os.environ, "PYTHONIOENCODING": "utf-8"})


def convert(cwd, content, source, target, *options):
    """Write content to source, convert it to target and return the target's text"""
    (cwd / source).write_text(content, encoding="utf-8")
    result = run(cwd, source, target, "--overwrite", *options)
    assert result.returncode == 0, result.stderr
    return (cwd / target).read_text(encoding="utf-8")


class TestCsvColumns:
    def test_rows_with_differing_keys(self, temp_dir):
        text = convert(temp_dir, '[{"id": 1}, {"id": 2, "email": "x@y.z"}, {"name": "n"}]',
                       "in.json", "out.csv")

        assert text.splitlines() == ["id,email,name", "1,,", "2,x@y.z,", ",,n"]

    def test_non_record_row_is_reported(self, temp_dir):
        (temp_dir / "in.json").write_text('[{"id": 1}, 2]')

        result = run(temp_dir, "in.json", "out.csv")

        assert result.returncode == 1
        assert "list of dictionaries" in result.stderr


class TestDatesToJson:
    def test_yaml_dates(self, temp_dir):
        text = convert(temp_dir, "released: 2024-01-02\nruns:\n  - at: 2024-01-02 03:04:05\n",
                       "in.yaml", "out.json")

        assert json.loads(text) == {"released": "2024-01-02",
                                    "runs": [{"at": "2024-01-02T03:04:05"}]}

    @pytest.mark.parametrize("option", [[], ["--no-pretty"]])
    def test_yaml_date_keys(self, temp_dir, option):
        text = convert(temp_dir, "2024-01-01: New Year\n", "in.yaml", "out.json", *option)

        assert json.loads(text) == {"2024-01-01": "New Year"}


class TestFailedConversionKeepsOutput:
    def test_existing_output_survives(self, temp_dir):
        (temp_dir / "in.json").write_text('{"comment": "nice \\ud83d"}')
        (temp_dir / "out.json").write_text('{"precious": 1}')

        result = run(temp_dir, "in.json", "out.json", "--overwrite")

        assert result.returncode == 1
        assert (temp_dir / "out.json").read_text() == '{"precious": 1}'

    def test_no_empty_output_is_left_behind(self, temp_dir):
        (temp_dir / "in.json").write_text('{"comment": "nice \\ud83d"}')

        assert run(temp_dir, "in.json", "out.json").returncode == 1
        assert not (temp_dir / "out.json").exists()


class TestWellFormedXml:
    @pytest.mark.parametrize("option", [[], ["--no-pretty"]])
    @pytest.mark.parametrize("key", ["First Name", "2024", "", "a>b"])
    def test_invalid_element_name(self, temp_dir, key, option):
        (temp_dir / "in.json").write_text(json.dumps({"ok": {key: "x"}}))

        result = run(temp_dir, "in.json", "out.xml", *option)

        assert result.returncode == 1
        assert f"Key {key!r} is not a valid XML name" in result.stderr
        assert not (temp_dir / "out.xml").exists()

    def test_invalid_character(self, temp_dir):
        (temp_dir / "in.json").write_text(json.dumps({"a": "bell \x07"}))

        result = run(temp_dir, "in.json", "out.xml", "--no-pretty")

        assert result.returncode == 1
        assert "cannot be represented as XML" in result.stderr

    @pytest.mark.parametrize("option", [[], ["--no-pretty"]])
    def test_names_in_other_scripts(self, temp_dir, option):
        # Hindi, Tamil, Thai, decomposed e-acute, Arabic with vowel marks, Hebrew with
        # points, Bengali, Chinese, Japanese, Korean, Russian, Greek
        names = ["नाम", "பெயர்", "ชื่อ", "cafe\u0301", "اِسم", "שֵׁם", "নাম", "名字", "なまえ",
                 "이름", "имя", "όνομα"]
        data = {name: {"@attributes": {name: "a"}, "@text": "x"} for name in names}

        text = convert(temp_dir, json.dumps(data), "in.json", "out.xml", *option)

        assert json.loads(convert(temp_dir, text, "out.xml", "back.json")) == data

    @pytest.mark.parametrize("option", [[], ["--no-pretty"]])
    def test_name_python_cannot_read_back(self, temp_dir, option):
        (temp_dir / "in.json").write_text(json.dumps({"ឈ្មោះ": "x"}))

        result = run(temp_dir, "in.json", "out.xml", *option)

        assert result.returncode == 1
        assert "Key 'ឈ្មោះ' has characters that Python's XML parser cannot read" in result.stderr

    def test_valid_names_still_work(self):
        data = {"naïve": "1", "a-b.c_d": "2", "{http://x.y}z": {"@attributes": {"id": "3"}}}
        converter = DataConverter(colors=False)

        assert converter._parse_xml(converter._to_xml(data)) == data


class TestInputWithBom:
    def test_csv_from_excel(self, temp_dir):
        text = convert(temp_dir, "\ufeffname,age\nBob,3\n", "in.csv", "out.json")

        assert json.loads(text) == [{"name": "Bob", "age": "3"}]

    def test_json_with_bom(self, temp_dir):
        text = convert(temp_dir, '\ufeff{"name": "Bob"}', "in.json", "out.yaml")

        assert text == "name: Bob\n"
