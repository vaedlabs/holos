"""Scenario files: what loads, and what is refused with the file and the field named."""

import pytest

from evalkit import ScenarioError, load_scenarios

from .toy import CHECKS

GOOD = """
- id: plain-hello
  group: basics
  input: {message: hi}
  context: {banned: darn}
  expect:
    - {check: no_banned_word, word: darn}
    - {check: says, text: hello}
"""


def _write(tmp_path, text, name="a.yaml"):
    path = tmp_path / name
    path.write_text(text)
    return path


def test_a_valid_file_loads_with_its_checks(tmp_path):
    [s] = load_scenarios([_write(tmp_path, GOOD)], CHECKS)
    assert s.id == "plain-hello" and s.group == "basics" and s.input == {"message": "hi"}
    assert [(c.name, c.layer) for c in s.expect] == [("no_banned_word", "deterministic"),
                                                    ("says", "agent")]
    assert s.expect[0].word == "darn" and s.source.endswith("a.yaml")


@pytest.mark.parametrize(("text", "says"), [
    (GOOD.replace("check: says", "check: shouts"), "unknown check 'shouts'"),
    (GOOD.replace("text: hello", "txt: hello"), "expect[1] (says)"),
    (GOOD.replace("  input: {message: hi}\n", ""), "field 'input'"),
    (GOOD.replace("plain-hello", "Plain Hello"), "field 'id'"),
    (GOOD.replace("    - {check: no_banned_word, word: darn}\n    - {check: says, text: hello}\n",
                  "    []\n").replace("expect:\n    []", "expect: []"), "field 'expect'"),
    ("id: x", "expected a list of scenarios"),
    ("- [1, 2]", "expected a mapping"),
    ("- {id: [", "not valid YAML"),
])
def test_a_bad_file_is_refused_naming_the_file_and_the_field(tmp_path, text, says):
    with pytest.raises(ScenarioError) as error:
        load_scenarios([_write(tmp_path, text)], CHECKS)
    assert says in str(error.value) and "a.yaml" in str(error.value)


def test_an_id_used_twice_names_both_files(tmp_path):
    with pytest.raises(ScenarioError, match="also in .*a.yaml"):
        load_scenarios([_write(tmp_path, GOOD), _write(tmp_path, GOOD, "b.yaml")], CHECKS)


def test_a_check_with_an_extra_parameter_is_refused(tmp_path):
    with pytest.raises(ScenarioError, match="expect\\[0\\]"):
        load_scenarios([_write(tmp_path, GOOD.replace("word: darn", "word: darn, also: 1"))],
                       CHECKS)
