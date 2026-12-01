import json
import subprocess
import sys
from pathlib import Path

import pytest

import llm
import summarize
import writer
from conftest import wait_job

ROOT = Path(__file__).resolve().parent.parent.parent
META = {"url": "u", "recorded": "r", "duration": 0, "model": "m", "language": "ur", "audio": "a", "speed": 1, "engine": "fake"}


def make_lesson(tmp_path, texts, *, step=20.0, issues=None, v2=True, course="C", lesson="Lesson", blocks=None):
    """A transcript .md and .json written by the real writer from invented lines."""
    segments = [{"id": i, "start": i * step, "end": i * step + step - 2, "text": t} for i, t in enumerate(texts)]
    result = {"text": " ".join(texts), "segments": segments, "language": "ur"}
    if v2:
        result.update({"v": 2, "speech_seconds": len(texts) * step, "issues": issues or [], "blocks": blocks or [],
                       "duration": len(texts) * step})
    md, js, _ = writer.write_transcript(tmp_path, course, lesson, result, META)
    return tmp_path / md


def texts(n, prefix="Line"):
    return [f"{prefix} {i} of the invented lecture about topic {i}" for i in range(n)]


@pytest.fixture(autouse=True)
def fake_notes(monkeypatch):
    monkeypatch.setenv("ATB_NOTES", "fake")
    for name in ("ANTHROPIC_API_KEY", "DEEPSEEK_API_KEY", "ATB_FAKE_REVIEW"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(llm, "_review", True)  # a test that changes the flag gets it back
    llm.reset()


class Script:
    """Replaces llm.chat: records every call and answers per purpose with what the test provides."""

    def __init__(self, monkeypatch, section=None, verify=None, summary="Scripted summary.", review=None, principles=None):
        self.calls, self.section, self.verify, self.summary = [], section, verify, summary
        self.review, self.principles = review, principles
        self.systems = []
        monkeypatch.setattr(llm, "chat", self.chat)

    def chat(self, system, user, *, max_tokens=8000, purpose="notes"):
        self.calls.append((purpose, user))
        self.systems.append((purpose, system))
        if purpose == "notes":
            answer = self.section(user) if callable(self.section) else self.section
        elif purpose == "verify":
            answer = self.verify(user) if callable(self.verify) else (self.verify or "[]")
        elif purpose == "review":
            answer = self.review(user) if callable(self.review) else (
                self.review if self.review is not None else {"items": [], "missing": [], "missing_qa": []})
        elif purpose == "principles":
            answer = self.principles(user) if callable(self.principles) else (
                self.principles if self.principles is not None else {"topics": []})
        else:
            answer = self.summary if purpose == "summary" else "[]"
        if isinstance(answer, Exception):
            raise answer
        return answer if isinstance(answer, str) else json.dumps(answer)

    def of(self, purpose):
        return [u for p, u in self.calls if p == purpose]

    def systems_of(self, purpose):
        return [x for p, x in self.systems if p == purpose]


def section_json(notes=(), qa=(), unclear=(), summary="Two sentences. Here.", turns=None):
    data = {"summary": summary, "notes": list(notes), "qa": list(qa), "unclear": list(unclear)}
    if turns is not None:
        data["turns"] = turns
    return data


def turn(t, who):
    return {"t": t, "who": who}


def note(t, text, kind="point"):
    return {"t": t, "kind": kind, "text": text}


def qa_item(t, question, answer_t="", answer=""):
    return {"t": t, "question": question, "answer_t": answer_t, "answer": answer}


def lines_of(texts_, step=20.0):
    return [summarize.Line(i * step, i * step + step - 2, t) for i, t in enumerate(texts_)]


# ---- sections ----------------------------------------------------------------------------------------------

def test_short_lesson_is_one_section():
    assert len(summarize.make_sections(lines_of(texts(40)))) == 1  # 40 lines of 18 s = 12 minutes


def test_long_lesson_is_cut_into_about_ten_minute_sections():
    lines = lines_of(texts(120))  # 36 minutes of speech
    sections = summarize.make_sections(lines)
    assert len(sections) == 4 and [l for s in sections for l in s] == lines
    for s in sections:
        assert 420 <= sum(l.speech for l in s) <= 780


def test_sections_are_cut_at_the_longest_pause_near_the_goal():
    lines = lines_of(texts(120))
    for l in lines[58:]:  # a 12 s pause before line 58, near the middle of a two-section split
        l.start += 12
        l.end += 12
    sections = summarize.make_sections(lines, target=1100.0)
    assert len(sections) == 2 and sections[1][0] is lines[58]


def test_sections_prefer_block_boundaries():
    lines = lines_of(texts(120))
    for l in lines:
        l.block = 0 if l.start < 1160 else 1
    sections = summarize.make_sections(lines, target=1100.0)
    assert sections[1][0].start == 1160 and sections[0][-1].block == 0 and sections[1][0].block == 1


def test_a_recording_played_at_double_speed_gets_sections_half_as_long():
    lines = lines_of(texts(120))  # 36 minutes of recording hold 72 minutes of speech at 2x
    sections = summarize.make_sections(lines, speed=2.0)
    assert len(sections) == 7 and [l for s in sections for l in s] == lines
    for s in sections:
        assert 210 <= sum(l.speech for l in s) <= 390


def test_a_short_fast_recording_is_cut_where_a_normal_one_is_not():
    lines = lines_of(texts(40))  # 12 minutes of recording
    assert len(summarize.make_sections(lines)) == 1
    assert len(summarize.make_sections(lines, speed=2.0)) == 2  # 24 minutes of speech


def test_the_playback_speed_comes_from_the_transcript_record():
    assert summarize.playback_speed({"speed": 2.0}) == 2.0
    assert summarize.playback_speed({"speed": "1.5"}) == 1.5
    for odd in ({}, {"speed": None}, {"speed": 0}, {"speed": "fast"}, {"speed": [2]}, {"speed": 9}, {"speed": -2}):
        assert summarize.playback_speed(odd) == 1.0


def test_a_fast_recording_gets_more_sections_in_the_notes(tmp_path):
    md = make_lesson(tmp_path, texts(60))  # 20 minutes of recording
    assert summarize.load_lesson(md)["speed"] == 1.0
    assert len(json.loads(summarize.summarize(md).with_suffix(".json").read_text(encoding="utf-8"))["sections"]) == 2
    record = md.with_suffix(".json")
    data = json.loads(record.read_text(encoding="utf-8"))
    data["speed"] = 2.0  # the pipeline writes the speed the lesson was played at
    record.write_text(json.dumps(data), encoding="utf-8")
    assert summarize.load_lesson(md)["speed"] == 2.0
    assert len(json.loads(summarize.summarize(md).with_suffix(".json").read_text(encoding="utf-8"))["sections"]) == 4


# ---- the file ----------------------------------------------------------------------------------------------

def read(out):
    return out.read_text(encoding="utf-8")


def saved(out):
    return json.loads(out.with_suffix(".json").read_text(encoding="utf-8"))


def test_fake_notes_keep_timestamps_and_layout(tmp_path):
    out = summarize.summarize(make_lesson(tmp_path, texts(9)))
    text = read(out)
    assert text.startswith("# Lesson - Notes\n\nSource transcript: 01-Lesson.md\n\n## Summary\n")
    assert text.index("## Summary") < text.index("## Key points")
    for heading in ("Step-by-step process", "Action items", "Terms and tools", "Instructor's tips and warnings",
                    "Questions from students", "Unclear in the recording"):
        assert f"## {heading}" not in text  # empty sections are left out
    for stamp in ("[00:00]", "[01:00]", "[02:00]"):  # the fake cites lines 0, 3, 6
        assert stamp in text
    assert saved(out)["sections"][0]["verified"] is True and len(saved(out)["sections"][0]["notes"]) == 3


def test_bad_timestamps_are_dropped_and_logged(tmp_path, monkeypatch):
    md = make_lesson(tmp_path, texts(6))
    Script(monkeypatch, section=section_json([note("00:20", "Real note"), note("09:59", "Floating note"),
                                              note("nonsense", "Bad stamp")]))
    out = summarize.summarize(md)
    text = read(out)
    assert "Real note [00:20]" in text and "Floating note" not in text and "Bad stamp" not in text
    assert [r["item"]["text"] for r in saved(out)["sections"][0]["rejected"]] == ["Floating note", "Bad stamp"]


def test_a_note_within_twenty_seconds_of_a_line_is_kept(tmp_path, monkeypatch):
    md = make_lesson(tmp_path, texts(3))  # lines at 0, 20, 40
    Script(monkeypatch, section=section_json([note("00:55", "Near the last line"), note("01:01", "Too far")]))
    text = read(summarize.summarize(md))
    assert "Near the last line [00:55]" in text and "Too far" not in text


def test_exchange_renders_as_q_and_a_lines(tmp_path):
    t = texts(9)
    t[3] = "the student asks what a keyword is"
    t[4] = "a keyword is what people type"
    text = read(summarize.summarize(make_lesson(tmp_path, t)))
    students = text.split("## Questions from students")[1]
    assert "- **Q [01:00]** the student asks what a keyword is\n  **A [01:20]** a keyword is what people type" in students
    assert "the student asks" not in text.split("## Questions from students")[0]


def test_exchange_without_a_next_line_has_no_answer(tmp_path):
    t = texts(3)
    t[2] = "the student asks last"
    text = read(summarize.summarize(make_lesson(tmp_path, t)))
    assert "- **Q [00:40]** the student asks last\n  **A** No clear answer in the recording." in text


def test_invented_answer_becomes_no_clear_answer(tmp_path):
    t = texts(9)
    t[3] = "the student asks something"
    t[4] = "INVENTED reply"
    out = summarize.summarize(make_lesson(tmp_path, t))
    text = read(out)
    assert "**Q [01:00]** the student asks something\n  **A** No clear answer in the recording." in text
    assert "INVENTED" not in text
    assert saved(out)["sections"][0]["qa"][0]["answer"] == ""


def test_invented_note_lands_under_unclear_as_unconfirmed(tmp_path):
    t = texts(9)
    t[3] = "Line 3 INVENTED claim"
    text = read(summarize.summarize(make_lesson(tmp_path, t)))
    head, unclear = text.split("## Unclear in the recording")
    assert "- Unconfirmed: Line 3 INVENTED claim [01:00]" in unclear and "INVENTED" not in head


def test_wrongspeaker_note_is_removed_and_kept_in_the_json(tmp_path):
    t = texts(9)
    t[3] = "Line 3 WRONGSPEAKER guess"
    out = summarize.summarize(make_lesson(tmp_path, t))
    assert "WRONGSPEAKER" not in read(out)
    assert [n["text"] for n in saved(out)["sections"][0]["wrong_speaker"]] == ["Line 3 WRONGSPEAKER guess"]


# ---- speaker turns -----------------------------------------------------------------------------------------

TURNS = [turn("00:00", "teacher"), turn("00:40", "student"), turn("01:20", "teacher")]  # lines every 20 s


def test_a_note_in_a_student_turn_is_removed_and_kept_under_wrong_speaker(tmp_path, monkeypatch):
    md = make_lesson(tmp_path, texts(6))
    Script(monkeypatch, section=section_json([note("00:20", "Teacher point"), note("00:40", "Student proposal")], turns=TURNS))
    out = summarize.summarize(md)
    text = read(out)
    assert "Teacher point [00:20]" in text and "Student proposal" not in text
    wrong = saved(out)["sections"][0]["wrong_speaker"]
    assert [(n["text"], n["verdict"]) for n in wrong] == [("Student proposal", "wrong_speaker")]


def test_turns_are_not_trusted_when_they_would_remove_most_notes(tmp_path, monkeypatch):
    md = make_lesson(tmp_path, texts(6))
    script = Script(monkeypatch, section=section_json(
        [note("00:20", "Teacher point"), note("00:40", "Labelled student one"), note("00:50", "Labelled student two")], turns=TURNS))
    out = summarize.summarize(md)
    text = read(out)
    assert all(x in text for x in ("Teacher point", "Labelled student one", "Labelled student two"))
    section = saved(out)["sections"][0]
    assert section["turns_trusted"] is False and section["wrong_speaker"] == []
    items = script.of("verify")[0]
    assert all(x in items for x in ("Teacher point", "Labelled student one", "Labelled student two"))


def test_a_tie_between_removed_and_kept_notes_still_removes(tmp_path, monkeypatch):
    md = make_lesson(tmp_path, texts(6))
    Script(monkeypatch, section=section_json([note("00:20", "Teacher point"), note("00:40", "Student proposal")], turns=TURNS))
    section = saved(summarize.summarize(md))["sections"][0]
    assert section["turns_trusted"] is True
    assert [n["text"] for n in section["wrong_speaker"]] == ["Student proposal"]


def test_a_note_removed_for_its_speaker_is_not_sent_to_verify(tmp_path, monkeypatch):
    md = make_lesson(tmp_path, texts(6))
    script = Script(monkeypatch, section=section_json([note("00:20", "Teacher point"), note("00:40", "Student proposal")], turns=TURNS))
    summarize.summarize(md)
    items = script.of("verify")[0]
    assert "Teacher point" in items and "Student proposal" not in items


def test_an_answer_in_a_student_turn_becomes_no_clear_answer(tmp_path, monkeypatch):
    md = make_lesson(tmp_path, texts(6))
    Script(monkeypatch, section=section_json(
        qa=[qa_item("00:40", "What is a niche?", "01:00", "A niche is a topic.")],
        turns=[turn("00:00", "teacher"), turn("00:40", "student")]))
    out = summarize.summarize(md)
    assert "**Q [00:40]** What is a niche?\n  **A** No clear answer in the recording." in read(out)
    rejected = saved(out)["sections"][0]["rejected"]
    assert [r["reason"] for r in rejected] == ["the answer is not in a teacher turn after the question"]


def test_an_answer_before_its_question_becomes_no_clear_answer(tmp_path, monkeypatch):
    md = make_lesson(tmp_path, texts(6))
    Script(monkeypatch, section=section_json(
        qa=[qa_item("01:00", "What is a niche?", "00:20", "A niche is a topic.")],
        turns=[turn("00:00", "teacher"), turn("00:40", "student"), turn("01:20", "teacher")]))
    out = summarize.summarize(md)
    assert "**Q [01:00]** What is a niche?\n  **A** No clear answer in the recording." in read(out)
    assert "A niche is a topic." not in read(out)


def test_a_question_in_a_teacher_turn_is_dropped(tmp_path, monkeypatch):
    md = make_lesson(tmp_path, texts(6))
    Script(monkeypatch, section=section_json(
        qa=[qa_item("00:20", "Teacher asks himself?", "00:40", "He answers."),
            qa_item("00:40", "Student asks?", "01:20", "Teacher replies.")], turns=TURNS))
    out = summarize.summarize(md)
    text = read(out)
    assert "Teacher asks himself?" not in text and "**Q [00:40]** Student asks?\n  **A [01:20]** Teacher replies." in text
    rejected = saved(out)["sections"][0]["rejected"]
    assert [r["reason"] for r in rejected] == ["the question is in a teacher turn"]


def test_a_reply_without_turns_behaves_as_before(tmp_path, monkeypatch):
    md = make_lesson(tmp_path, texts(6))
    Script(monkeypatch, section=section_json([note("00:20", "Plain note")], qa=[qa_item("00:40", "Plain question?", "01:00", "Plain answer.")]))
    out = summarize.summarize(md)
    text = read(out)
    assert "Plain note [00:20]" in text and "**Q [00:40]** Plain question?\n  **A [01:00]** Plain answer." in text
    assert saved(out)["sections"][0]["turns"] == [] and saved(out)["sections"][0]["wrong_speaker"] == []


def test_bad_turn_entries_are_ignored_and_a_non_list_is_a_wrong_shape(tmp_path, monkeypatch):
    lines = lines_of(texts(6))
    data = {"turns": [turn("00:00", " Teacher "), turn("nonsense", "student"), turn("09:59", "student"),
                      turn("00:40", "principal"), "text", turn("00:20", "STUDENT")]}
    assert summarize.parse_turns(data, lines) == [(0.0, "teacher"), (20.0, "student")]
    assert summarize.parse_turns({}, lines) == [] and summarize.parse_turns({"turns": [turn("x", "student")]}, lines) == []
    md = make_lesson(tmp_path, texts(3))
    answers = iter([json.dumps({**section_json(), "turns": "x"}), json.dumps(section_json([note("00:00", "Second try")]))])
    script = Script(monkeypatch, section=lambda user: next(answers))
    assert "Second try [00:00]" in read(summarize.summarize(md))
    assert len(script.of("notes")) == 2


def test_the_section_record_carries_the_turns(tmp_path, monkeypatch):
    md = make_lesson(tmp_path, texts(6))
    Script(monkeypatch, section=section_json(turns=[turn("01:20", "teacher"), turn("00:00", "student")]))
    assert saved(summarize.summarize(md))["sections"][0]["turns"] == [
        {"t": "00:00", "sec": 0.0, "who": "student"}, {"t": "01:20", "sec": 80.0, "who": "teacher"}]


def test_teacher_near_allows_a_few_seconds_of_slack():
    turns = [(0.0, "student"), (22.0, "teacher")]
    assert summarize.teacher_near(turns, 30.0)       # inside a teacher turn
    assert summarize.teacher_near(turns, 20.0)       # student turn, teacher starts 2 s later
    assert not summarize.teacher_near(turns, 18.0)   # teacher starts 4 s later
    assert summarize.teacher_near([], 5.0)           # no turns


def _slack_lines():
    return [summarize.Line(float(i * 2), i * 2 + 1.5, f"Invented line {i}") for i in range(30)]  # a line every 2 s


def test_a_student_turn_note_just_before_a_teacher_turn_is_kept():
    lines = _slack_lines()
    turns = [turn("00:00", "teacher"), turn("00:10", "student"), turn("00:30", "teacher")]
    data = {"turns": turns, "notes": [note("00:28", "Close to the teacher"), note("00:26", "Too far from the teacher")]}
    checked = summarize.check_section(data, lines, None)
    assert [n["text"] for n in checked["notes"]] == ["Close to the teacher"]
    assert [n["text"] for n in checked["wrong_speaker"]] == ["Too far from the teacher"]


def test_an_answer_in_a_student_turn_just_before_a_teacher_turn_is_kept():
    lines = _slack_lines()
    turns = [turn("00:00", "teacher"), turn("00:10", "student"), turn("00:30", "teacher")]
    data = {"turns": turns, "qa": [qa_item("00:12", "Why?", "00:28", "Because."), qa_item("00:12", "Why again?", "00:24", "Because.")]}
    qa = summarize.check_section(data, lines, None)["qa"]
    assert [(q["answer"], q["answer_t"]) for q in qa] == [("Because.", "00:28"), ("", "")]


def test_who_at_finds_the_speaker_for_a_time():
    turns = [(20.0, "student"), (60.0, "teacher")]
    assert summarize.who_at([], 30.0) is None
    assert summarize.who_at(turns, 5.0) == "student"    # before the first turn
    assert summarize.who_at(turns, 60.0) == "teacher"   # exactly at a turn
    assert summarize.who_at(turns, 59.6) == "teacher"   # within the half-second margin
    assert summarize.who_at(turns, 40.0) == "student"   # between turns
    assert summarize.who_at(turns, 500.0) == "teacher"  # after the last turn


def test_more_than_five_unclear_entries_are_cut_to_five(tmp_path, monkeypatch):
    md = make_lesson(tmp_path, texts(10))
    Script(monkeypatch, section=section_json(unclear=[
        {"t": f"{i * 20 // 60:02d}:{i * 20 % 60:02d}", "until": "03:00", "why": f"garbled {i}"} for i in range(8)]))
    out = summarize.summarize(md)
    text = read(out)
    assert text.count("garbled") == 5 and "garbled 4" in text and "garbled 5" not in text
    assert "[00:00 to 03:00] garbled 0" in text
    assert len(saved(out)["sections"][0]["rejected"]) == 3


def test_unclear_entry_on_a_known_gap_or_unknown_time_is_dropped(tmp_path, monkeypatch):
    issues = [{"kind": "unclear", "start": 40.0, "end": 100.0, "detail": "loop"}]
    md = make_lesson(tmp_path, texts(6), issues=issues)
    Script(monkeypatch, section=section_json(unclear=[
        {"t": "00:40", "until": "01:00", "why": "dup of known gap"}, {"t": "09:00", "until": "09:10", "why": "nowhere"},
        {"t": "01:40", "until": "01:50", "why": "fresh"}]))
    text = read(summarize.summarize(md))
    assert "dup of known gap" not in text and "nowhere" not in text and "[01:40 to 01:50] fresh" in text


def test_transcript_unclear_issue_appears_in_the_unclear_section(tmp_path):
    issues = [{"kind": "unclear", "start": 40.0, "end": 100.0, "detail": "loop"}]
    md = make_lesson(tmp_path, texts(3), issues=issues)
    assert "[unclear until 01:40]" in read(md)
    text = read(summarize.summarize(md))
    assert "- [00:40 to 01:40] the recording could not be transcribed" in text.split("## Unclear in the recording")[1]


def test_no_check_number_text_anywhere(tmp_path, monkeypatch):
    t = texts(3)
    t[1] = "the limit is 300 searches"
    md = make_lesson(tmp_path, t)
    Script(monkeypatch, section=section_json([note("00:20", "The limit is 300 searches"),
                                              note("00:20", "The limit is 500 searches")]))
    out = summarize.summarize(md)
    assert "check number" not in read(out) and "(check" not in read(out)
    notes = saved(out)["sections"][0]["notes"]
    assert notes[0]["unsupported_numbers"] == [] and notes[1]["unsupported_numbers"] == ["500"]


def test_nothing_to_teach_gives_the_no_teaching_points_line(tmp_path, monkeypatch):
    md = make_lesson(tmp_path, texts(3))
    Script(monkeypatch, section=section_json())
    text = read(summarize.summarize(md))
    assert "## Key points\n\n- No teaching points were found in this lesson." in text


def test_old_shape_json_still_works(tmp_path):
    md = make_lesson(tmp_path, texts(9), v2=False)
    assert "v" not in json.loads(md.with_suffix(".json").read_text(encoding="utf-8"))
    text = read(summarize.summarize(md))
    assert "## Key points" in text and "[00:00]" in text


def test_notes_work_without_a_json_file(tmp_path):
    md = make_lesson(tmp_path, texts(9))
    md.with_suffix(".json").unlink()
    assert "[00:00]" in read(summarize.summarize(md))


def test_steps_actions_terms_and_tips_get_their_own_sections(tmp_path, monkeypatch):
    md = make_lesson(tmp_path, texts(8))
    Script(monkeypatch, section=section_json([note("00:00", "Open the tool", "step"), note("00:20", "Pick a niche", "step"),
                                              note("00:40", "Try it yourself", "action"),
                                              note("01:00", "Ahrefs is a tool", "term"), note("01:20", "Never skip it", "tip"),
                                              note("01:40", "A rule", "weird-kind")]))
    text = read(summarize.summarize(md))
    assert "1. Open the tool [00:00]\n2. Pick a niche [00:20]" in text and "- [ ] Try it yourself [00:40]" in text
    assert "## Terms and tools\n\n- Ahrefs is a tool [01:00]" in text
    assert "## Instructor's tips and warnings\n\n- Never skip it [01:20]" in text
    assert "## Key points\n\n- A rule [01:40]" in text


def test_the_glossary_normalises_lines_before_the_model_sees_them(tmp_path, monkeypatch):
    md = make_lesson(tmp_path, ["use the کیورڈ tool", "second", "third"])
    (tmp_path / "notes" / "C" / "glossary.txt").write_text("keyword = کیورڈ\nSemrush\n", encoding="utf-8")
    script = Script(monkeypatch, section=section_json())
    summarize.summarize(md)
    prompt = script.of("notes")[0]
    assert "use the keyword tool" in prompt and "Glossary terms (spell them exactly like this): keyword, Semrush" in prompt


# ---- calls -------------------------------------------------------------------------------------------------

def test_each_line_is_sent_once_in_the_section_prompts(tmp_path, monkeypatch):
    md = make_lesson(tmp_path, texts(120))  # four sections
    script = Script(monkeypatch, section=section_json())
    summarize.summarize(md)
    prompts = script.of("notes")
    assert len(prompts) == 4
    for i in range(120):
        assert sum(f"{p}".count(f"Line {i} of the invented") for p in prompts) == 1
    assert all("## Plain text" not in p and p.count("<lines>") == 1 for p in prompts)
    assert "none, this is the first section" in prompts[0] and "Two sentences. Here." in prompts[1]
    assert [p for p, _ in script.calls].count("verify") == 0  # no bullets, nothing to verify
    assert len(script.of("summary")) == 1


def test_verify_and_summary_calls(tmp_path, monkeypatch):
    md = make_lesson(tmp_path, texts(6))
    script = Script(monkeypatch, section=section_json([note("00:00", "A point")]))
    summarize.summarize(md)
    assert [p for p, _ in script.calls] == ["notes", "verify", "summary"]
    assert "<items>" in script.of("verify")[0] and "A point" in script.of("summary")[0]


def test_fenced_json_is_accepted(tmp_path, monkeypatch):
    md = make_lesson(tmp_path, texts(3))
    Script(monkeypatch, section="Here you go:\n```json\n" + json.dumps(section_json([note("00:00", "Fenced")])) + "\n```")
    assert "Fenced [00:00]" in summarize.summarize(md).read_text(encoding="utf-8")


def test_invalid_json_is_retried_once(tmp_path, monkeypatch):
    md = make_lesson(tmp_path, texts(3))
    answers = iter(["not json at all", json.dumps(section_json([note("00:00", "Second try")]))])
    script = Script(monkeypatch, section=lambda user: next(answers))
    assert "Second try [00:00]" in summarize.summarize(md).read_text(encoding="utf-8")
    assert "Return valid JSON only" in script.of("notes")[1] and "Return valid JSON only" not in script.of("notes")[0]


def test_a_failed_section_is_marked_and_the_rest_continue(tmp_path, monkeypatch):
    md = make_lesson(tmp_path, texts(120))
    count = {"n": 0}

    def section(user):
        count["n"] += 1
        return "garbage" if count["n"] in (2, 3) else section_json([note("00:00", "ok")])

    Script(monkeypatch, section=section)
    # attempts: section 1 ok (1), section 2 fails twice (2, 3), sections 3 and 4 ok
    out = summarize.summarize(md)
    text = out.read_text(encoding="utf-8")
    assert "notes could not be generated for this part" in text
    saved = json.loads(out.with_suffix(".json").read_text(encoding="utf-8"))
    assert [s["ok"] for s in saved["sections"]] == [True, False, True, True]


def test_more_than_half_failed_sections_raise(tmp_path, monkeypatch):
    md = make_lesson(tmp_path, texts(120))
    Script(monkeypatch, section="garbage")
    with pytest.raises(RuntimeError, match="4 of 4 sections"):
        summarize.summarize(md)
    assert not md.with_name(md.stem + "-notes.md").exists()


def test_a_provider_error_in_one_section_is_a_failed_section(tmp_path, monkeypatch):
    md = make_lesson(tmp_path, texts(120))
    answers = iter([RuntimeError("rate limited"), section_json(), section_json(), section_json()])
    Script(monkeypatch, section=lambda user: next(answers))
    saved = json.loads(summarize.summarize(md).with_suffix(".json").read_text(encoding="utf-8"))
    assert [s["ok"] for s in saved["sections"]] == [False, True, True, True]


def test_no_provider_raises_clearly(tmp_path, monkeypatch):
    md = make_lesson(tmp_path, texts(3))
    monkeypatch.delenv("ATB_NOTES")
    with pytest.raises(RuntimeError, match="no notes AI key"):
        summarize.summarize(md)


def test_a_failed_verification_keeps_the_bullets(tmp_path, monkeypatch):
    md = make_lesson(tmp_path, texts(3))
    Script(monkeypatch, section=section_json([note("00:00", "Kept")]), verify="garbage")
    out = summarize.summarize(md)
    assert "Kept [00:00]" in out.read_text(encoding="utf-8")
    assert json.loads(out.with_suffix(".json").read_text(encoding="utf-8"))["sections"][0]["verified"] is False


def test_empty_transcript_makes_no_model_call(tmp_path, monkeypatch):
    md = make_lesson(tmp_path, [])
    script = Script(monkeypatch, section=section_json())
    assert "No speech could be read" in summarize.summarize(md).read_text(encoding="utf-8")
    assert script.calls == []


# ---- command line and pipeline -----------------------------------------------------------------------------

def test_cli_writes_notes(tmp_path):
    md = make_lesson(tmp_path / "data", texts(9))
    env = {"ATB_NOTES": "fake", "ATB_APP_DIR": str(tmp_path / "app"), "PATH": "/usr/bin:/bin"}
    r = subprocess.run([sys.executable, str(ROOT / "addons" / "notes" / "make_notes.py"), str(md)], cwd=tmp_path, env=env,
                       capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
    assert r.stdout.strip() == "01-Lesson.md -> 01-Lesson-notes.md"
    assert (md.with_name("01-Lesson-notes.md")).exists() and (md.with_name("01-Lesson-notes.json")).exists()


def test_notes_failure_does_not_fail_the_lesson(env, monkeypatch, webm20):
    monkeypatch.setenv("AUTO_NOTES", "1")
    from fastapi.testclient import TestClient
    import server

    def boom(*a, **k):
        raise RuntimeError("the notes AI exploded")

    monkeypatch.setattr(llm, "chat", boom)
    with TestClient(server.create_app(), base_url=f"http://127.0.0.1:{env['port']}") as c:
        r = c.post("/transcribe", files={"audio": ("l.webm", webm20.read_bytes(), "audio/webm")},
                   data={"course": "C", "lesson": "L"})
        job = wait_job(c, r.json()["job_id"])
    assert job["status"] == "done" and job["notes"] is None and "exploded" in job["notes_error"] and job["output"]


def test_pipeline_applies_the_course_glossary_and_copies_the_starter(env, monkeypatch, webm20):
    monkeypatch.setenv("AUTO_NOTES", "1")
    from fastapi.testclient import TestClient
    import server
    course_dir = env["data"] / "notes" / "Glossary-Course"
    with TestClient(server.create_app(), base_url=f"http://127.0.0.1:{env['port']}") as c:
        r = c.post("/transcribe", files={"audio": ("l.webm", webm20.read_bytes(), "audio/webm")},
                   data={"course": "Glossary-Course", "lesson": "L", "speed": "1"})
        job = wait_job(c, r.json()["job_id"])
    starter = (ROOT / "glossaries" / "seo-starter.txt").read_text(encoding="utf-8")
    assert (course_dir / "glossary.txt").read_text(encoding="utf-8") == starter
    assert job["notes"] and (env["data"] / job["notes"]).exists()


def test_pipeline_glossary_fixes_text_and_keeps_raw_text(env, webm20):
    from fastapi.testclient import TestClient
    import server
    course_dir = env["data"] / "notes" / "Gl"
    course_dir.mkdir(parents=True)
    (course_dir / "glossary.txt").write_text("thing = Line\n", encoding="utf-8")
    with TestClient(server.create_app(), base_url=f"http://127.0.0.1:{env['port']}") as c:
        r = c.post("/transcribe", files={"audio": ("l.webm", webm20.read_bytes(), "audio/webm")},
                   data={"course": "Gl", "lesson": "L", "speed": "1"})
        job = wait_job(c, r.json()["job_id"])
    md = (env["data"] / job["output"]).read_text(encoding="utf-8")
    assert "thing 0 covers" in md and "Line 0 covers" not in md
    saved = json.loads((env["data"] / job["output"]).with_suffix(".json").read_text(encoding="utf-8"))
    assert saved["segments"][0]["raw_text"].strip().startswith("Line 0") and saved["corrections"][0]["to"] == "thing"


def test_glossary_can_be_switched_off(env, monkeypatch, webm20):
    monkeypatch.setenv("ATB_GLOSSARY", "0")
    from fastapi.testclient import TestClient
    import server
    with TestClient(server.create_app(), base_url=f"http://127.0.0.1:{env['port']}") as c:
        r = c.post("/transcribe", files={"audio": ("l.webm", webm20.read_bytes(), "audio/webm")},
                   data={"course": "Off", "lesson": "L"})
        wait_job(c, r.json()["job_id"])
    assert not (env["data"] / "notes" / "Off" / "glossary.txt").exists()


# ---- roman transcripts and the second hearing --------------------------------------------------------------

def write_second(md, rows):
    """A <stem>.second.json next to the transcript; rows are (start seconds, text)."""
    segments = [{"start": t, "end": t + 5, "text": text} for t, text in rows]
    md.with_name(md.stem + ".second.json").write_text(json.dumps({"segments": segments}), encoding="utf-8")


URDU_LINES = ["یہ ایک فرضی لیکچر ہے", "دوسری لائن یہاں ہے", "تیسری لائن بھی ہے"]


def test_builders_without_roman_or_second_return_the_old_prompts():
    assert summarize.section_system(False, False) == summarize.SECTION_SYSTEM
    assert summarize.verify_system(False) == summarize.VERIFY_SYSTEM


def test_roman_section_prompt_swaps_only_the_about_paragraph():
    text = summarize.section_system(True, False)
    assert summarize.ROMAN_ABOUT in text and "sometimes spelled phonetically in Urdu script" not in text
    assert "Reply with JSON only, no other text, in exactly this shape and key order:" in text
    for heading in ("First fill \"turns\"", "What goes in \"notes\"", "What goes in \"qa\"", "What goes in \"unclear\"",
                    "Rules for all text:"):
        assert heading in text
    assert text.split("\n\nAbout the transcript:")[0] == summarize.SECTION_SYSTEM.split("\n\nAbout the transcript:")[0]
    assert text.split("\n\nReply with JSON only")[1] == summarize.SECTION_SYSTEM.split("\n\nReply with JSON only")[1]


def test_second_hearing_is_added_to_the_section_and_verify_prompts():
    assert summarize.section_system(False, True) == summarize.SECTION_SYSTEM + "\n\n" + summarize.SECOND_SECTION
    assert summarize.section_system(True, True).endswith(summarize.SECOND_SECTION)
    lines = summarize.verify_system(True).splitlines()
    i = next(n for n, l in enumerate(lines) if l.startswith("Reply with JSON only"))
    assert lines[i - 1] == summarize.SECOND_VERIFY


def test_urdu_lesson_without_a_second_file_sends_the_old_prompts(tmp_path, monkeypatch):
    md = make_lesson(tmp_path, URDU_LINES)
    script = Script(monkeypatch, section=section_json([note("00:00", "A point")]))
    out = summarize.summarize(md)
    assert script.systems_of("notes") == [summarize.SECTION_SYSTEM]
    assert script.systems_of("verify") == [summarize.VERIFY_SYSTEM]
    assert "<second_hearing>" not in script.of("notes")[0] + script.of("verify")[0]
    assert saved(out)["script"] == "urdu" and saved(out)["second_hearing"] is False


def test_roman_lesson_uses_the_roman_prompt(tmp_path, monkeypatch):
    md = make_lesson(tmp_path, texts(6))
    script = Script(monkeypatch, section=section_json())
    out = summarize.summarize(md)
    assert summarize.ROMAN_ABOUT in script.systems_of("notes")[0]
    assert saved(out)["script"] == "roman" and saved(out)["second_hearing"] is False


def test_script_is_decided_by_more_than_half_of_the_lines():
    def lines(*texts_):
        return [summarize.Line(i, i + 1, t) for i, t in enumerate(texts_)]
    assert summarize.is_roman(lines("one", "two", "یہ ہے")) is True
    assert summarize.is_roman(lines("one", "یہ ہے")) is False  # exactly half is not more than half
    assert summarize.is_roman(lines("123", "یہ ہے", "کیا")) is False  # a line without a letter is not counted
    assert summarize.is_roman([]) is False
    assert summarize.is_roman([summarize.Line(0, 5, "", True)]) is False


def test_second_hearing_reaches_the_section_and_verify_calls(tmp_path, monkeypatch):
    md = make_lesson(tmp_path, texts(6))
    write_second(md, [(2, "pehli second line"), (65, "doosri second line")])
    script = Script(monkeypatch, section=section_json([note("00:00", "A point")]))
    out = summarize.summarize(md)
    block = "<second_hearing>\n[00:02] pehli second line\n[01:05] doosri second line\n</second_hearing>"
    assert script.of("notes")[0].endswith("\n\n" + block)
    assert script.systems_of("notes")[0].endswith(summarize.SECOND_SECTION)
    assert script.of("verify")[0].endswith("\n\n" + block)
    assert summarize.SECOND_VERIFY in script.systems_of("verify")[0]
    assert saved(out)["second_hearing"] is True


def test_each_section_gets_only_its_own_second_hearing(tmp_path, monkeypatch):
    md = make_lesson(tmp_path, texts(120))  # four sections of about ten minutes
    write_second(md, [(100, "early second line"), (1250, "late second line")])
    script = Script(monkeypatch, section=section_json())
    out = summarize.summarize(md)
    prompts, systems = script.of("notes"), script.systems_of("notes")
    spans = [(s["start"], s["end"]) for s in saved(out)["sections"]]
    assert len(prompts) == 4
    for (start, end), prompt, system in zip(spans, prompts, systems):
        for t, word in ((100, "early second line"), (1250, "late second line")):
            assert (word in prompt) == (start - 20 <= t <= end + 5)
        has = "<second_hearing>" in prompt
        assert has == any(start - 20 <= t <= end + 5 for t in (100, 1250))
        assert system.endswith(summarize.SECOND_SECTION) == has
        assert (system == summarize.section_system(True, has))
    assert "<second_hearing>" not in prompts[1] and systems[1] == summarize.section_system(True, False)


def test_hearing_block_keeps_lines_from_twenty_seconds_before_to_five_after():
    second = [(79, "a"), (80, "b"), (205, "c"), (206, "d")]
    assert summarize.hearing_block(second, 100, 200) == "<second_hearing>\n[01:20] b\n[03:25] c\n</second_hearing>"
    assert summarize.hearing_block(second, 1000, 1100) == "" and summarize.hearing_block([], 0, 100) == ""


def test_load_second_gives_nothing_for_a_missing_or_bad_file(tmp_path):
    md = make_lesson(tmp_path, texts(3))
    assert summarize.load_second(md) == []
    second = md.with_name(md.stem + ".second.json")
    second.write_text("not json at all", encoding="utf-8")
    assert summarize.load_second(md) == []
    second.write_text(json.dumps([{"start": 0, "text": "x"}]), encoding="utf-8")
    assert summarize.load_second(md) == []
    second.write_text(json.dumps({"segments": "x"}), encoding="utf-8")
    assert summarize.load_second(md) == []


def test_load_second_skips_empty_text_and_sorts_by_start(tmp_path):
    md = make_lesson(tmp_path, texts(3))
    write_second(md, [(30, "later"), (10, "  "), (5, "sooner"), (20, "")])
    assert summarize.load_second(md) == [(5.0, "sooner"), (30.0, "later")]


def test_the_glossary_reaches_the_second_hearing(tmp_path, monkeypatch):
    md = make_lesson(tmp_path, texts(6))
    (tmp_path / "notes" / "C" / "glossary.txt").write_text("keyword = كيورڈ\nSemrush\n", encoding="utf-8")
    write_second(md, [(10, "use the كيورڈ tool")])
    assert summarize.load_second(md, glossary_mod_load(md)) == [(10.0, "use the keyword tool")]
    script = Script(monkeypatch, section=section_json())
    summarize.summarize(md)
    assert "[00:10] use the keyword tool" in script.of("notes")[0]


def glossary_mod_load(md):
    return summarize.glossary_mod.load(md.parent / "glossary.txt")


def test_notes_show_section_and_teacher_after_the_source_line(tmp_path):
    md = make_lesson(tmp_path, texts(9))
    md.write_text(md.read_text(encoding="utf-8").replace(
        "lesson: Lesson\n", "lesson: Lesson\nteacher: Sample Teacher\n").replace(
        "course: C\n", "course: C\nsection: Link building\n"), encoding="utf-8")
    lesson = summarize.load_lesson(md)
    assert lesson["lesson_section"] == "Link building" and lesson["teacher"] == "Sample Teacher"
    text = read(summarize.summarize(md))
    assert text.startswith("# Lesson - Notes\n\nSource transcript: 01-Lesson.md\nSection: Link building\n"
                           "Teacher: Sample Teacher\n\n## Summary\n")


def test_notes_are_unchanged_without_section_and_teacher(tmp_path):
    md = make_lesson(tmp_path, texts(9))
    lesson = summarize.load_lesson(md)
    assert lesson["lesson_section"] == "" and lesson["teacher"] == ""
    text = read(summarize.summarize(md))
    assert "Section:" not in text and "Teacher:" not in text
    assert text.startswith("# Lesson - Notes\n\nSource transcript: 01-Lesson.md\n\n## Summary\n")


# ---- the review by the review model ------------------------------------------------------------------------

DATE = "1 Dec 2026"
PLAIN_ORDER = ("v", "lesson", "source", "summary", "unclear_spans", "script", "second_hearing", "sections")
PLAIN_KEYS = set(PLAIN_ORDER)


def review_run(monkeypatch, state="ok", **scripts):
    """A review run with scripted answers: the state is set, the date is fixed, llm.chat is replaced."""
    monkeypatch.setattr(llm, "review_state", lambda: state)
    monkeypatch.setattr(summarize, "today", lambda: DATE)
    return Script(monkeypatch, **scripts)


def verdicts(*items, missing=(), missing_qa=()):
    return {"items": list(items), "missing": list(missing), "missing_qa": list(missing_qa)}


def first_stamp(user):
    """The first line stamp of the <lines> block, so each part of a long lesson can cite a real line."""
    import re
    return re.search(r"<lines>\n\[(\d+:\d\d)\]", user).group(1)


def corrections_of(text):
    return text.split("## Corrections (" + DATE + ")\n\n")[1]


@pytest.mark.parametrize("state", ["absent", "off"])
def test_a_plain_run_stays_plain(tmp_path, monkeypatch, state):
    md = make_lesson(tmp_path, texts(6))
    script = review_run(monkeypatch, state, section=section_json([note("00:20", "A point")]))
    out = summarize.summarize(md)
    assert [p for p, _ in script.calls] == ["notes", "verify", "summary"]
    text = read(out)
    for word in ("Principles", "Corrections", "Checked against", "Not reviewed", "(corrected)", "(added)"):
        assert word not in text
    assert set(saved(out)) == PLAIN_KEYS
    assert all("reviewed" not in s and "corrections" not in s and "removed" not in s for s in saved(out)["sections"])


def test_build_markdown_without_review_is_the_old_text():
    sections = [{"ok": True, "start": 0, "end": 100, "summary": "s", "unclear": [], "unconfirmed": [],
                 "notes": [{"t": "00:20", "sec": 20.0, "kind": "point", "text": "A point"}],
                 "qa": [{"t": "00:40", "sec": 40.0, "question": "Why?", "answer": "Because.", "answer_t": "01:00"}]}]
    assert summarize.build_markdown("T", "src.md", "Sum.", sections, []) == (
        "# T - Notes\n\nSource transcript: src.md\n\n## Summary\n\nSum.\n\n## Key points\n\n- A point [00:20]\n\n"
        "## Questions from students\n\n- **Q [00:40]** Why?\n  **A [01:00]** Because.\n")


def test_review_system_adds_the_second_hearing_before_the_reply_line():
    assert summarize.review_system(False) == summarize.REVIEW_SYSTEM
    lines = summarize.review_system(True).splitlines()
    i = next(n for n, l in enumerate(lines) if l.startswith("Reply with JSON only"))
    assert lines[i - 2] == summarize.SECOND_REVIEW and lines[i - 1] == ""
    assert summarize.review_system(True).replace("\n\n" + summarize.SECOND_REVIEW, "") == summarize.REVIEW_SYSTEM


def test_a_fix_on_a_note_replaces_the_text_and_is_listed(tmp_path, monkeypatch):
    md = make_lesson(tmp_path, texts(6))
    review_run(monkeypatch, section=section_json([note("00:20", "Wrong text"), note("00:40", "Same text"),
                                                  note("01:00", "Empty fix")]),
               review=verdicts({"id": 0, "verdict": "fix", "text": "Right  text", "why": "The teacher says right at 00:20."},
                               {"id": 1, "verdict": "fix", "text": "Same text", "why": "x"},
                               {"id": 2, "verdict": "fix", "text": "  ", "why": "x"}))
    out = summarize.summarize(md)
    text = read(out)
    assert "- Right text (corrected) [00:20]" in text and "Wrong text" not in text
    assert "- Same text [00:40]" in text and "- Empty fix [01:00]" in text
    assert text.count("(corrected)") == 1
    assert corrections_of(text) == "- [00:20] corrected: The teacher says right at 00:20.\n"
    note_ = saved(out)["sections"][0]["notes"][0]
    assert note_["corrected"] is True and note_["verdict"] == "supported"


def test_a_fix_without_a_why_quotes_the_old_text(tmp_path, monkeypatch):
    md = make_lesson(tmp_path, texts(3))
    review_run(monkeypatch, section=section_json([note("00:20", "Old words")]),
               review=verdicts({"id": 0, "verdict": "fix", "text": "New words"}))
    assert '- [00:20] corrected: was "Old words"' in read(summarize.summarize(md))


def test_a_fix_recomputes_the_number_and_term_checks(tmp_path, monkeypatch):
    t = texts(3)
    t[1] = "the limit is 300 searches"
    md = make_lesson(tmp_path, t)
    review_run(monkeypatch, section=section_json([note("00:20", "The limit is 500 searches")]),
               review=verdicts({"id": 0, "verdict": "fix", "text": "The limit is 300 searches", "why": "w"}))
    kept = saved(summarize.summarize(md))["sections"][0]["notes"][0]
    assert kept["unsupported_numbers"] == [] and kept["text"] == "The limit is 300 searches"


def test_a_dropped_note_is_removed_and_not_unconfirmed(tmp_path, monkeypatch):
    md = make_lesson(tmp_path, texts(6))
    review_run(monkeypatch, section=section_json([note("00:20", "Dropped note"), note("00:40", "Kept note")]),
               review=verdicts({"id": 0, "verdict": "drop", "why": "Not said near 00:20."}))
    out = summarize.summarize(md)
    text = read(out)
    assert "Kept note [00:40]" in text and "Unconfirmed" not in text and "Unclear in the recording" not in text
    assert text.count("Dropped note") == 1 and "- [00:20] removed: Dropped note (Not said near 00:20.)" in corrections_of(text)
    section = saved(out)["sections"][0]
    assert [n["text"] for n in section["removed"]] == ["Dropped note"] and section["removed"][0]["why"] == "Not said near 00:20."
    assert [c["kind"] for c in section["corrections"]] == ["removed"]


def test_a_wrong_speaker_note_is_removed_and_kept_in_the_record(tmp_path, monkeypatch):
    md = make_lesson(tmp_path, texts(6))
    review_run(monkeypatch, section=section_json([note("00:20", "Student guess"), note("00:40", "Teacher rule")]),
               review=verdicts({"id": 0, "verdict": "wrong_speaker", "why": "A student says it at 00:20."}))
    out = summarize.summarize(md)
    text = read(out)
    assert "Teacher rule [00:40]" in text and text.count("Student guess") == 1
    assert "- [00:20] a student said it, not the teacher: Student guess" in corrections_of(text)
    wrong = saved(out)["sections"][0]["wrong_speaker"]
    assert [(n["text"], n["verdict"]) for n in wrong] == [("Student guess", "wrong_speaker")]


def test_missing_notes_are_added_with_the_mark(tmp_path, monkeypatch):
    md = make_lesson(tmp_path, texts(6))
    missing = [{"t": "00:40", "kind": "point", "text": "Added point"},
               {"t": "09:59", "kind": "point", "text": "Floating point"},
               {"t": "00:40", "kind": "point", "text": "existing   NOTE"},
               {"t": "01:00", "kind": "step", "text": "Added step"},
               {"t": "01:20", "kind": "tip", "text": "Added tip"},
               {"t": "01:40", "kind": "weird", "text": "Fourth valid one"}, "junk", {"t": "00:20", "text": ""}]
    review_run(monkeypatch, section=section_json([note("00:20", "Existing note"), note("00:00", "First step", "step")]),
               review=verdicts(missing=missing))
    out = summarize.summarize(md)
    text = read(out)
    assert "- (added) Added point [00:40]" in text and "1. First step [00:00]\n2. (added) Added step [01:00]" in text
    assert "- (added) Added tip [01:20]" in text.split("## Instructor's tips and warnings")[1]
    for gone in ("Floating point", "Fourth valid one"):  # no real line, and more than MISSING_MAX
        assert gone not in text
    assert text.count("Existing note") == 1 and text.count("existing   NOTE") == 0
    added = [c for c in saved(out)["corrections"] if c["kind"] == "added"]
    assert [c["now"] for c in added] == ["Added point", "Added step", "Added tip"]
    assert "- [00:40] added: Added point" in corrections_of(text)
    assert summarize.MISSING_MAX == 3 and saved(out)["sections"][0]["notes"][0]["sec"] == 0.0


def test_an_added_note_with_an_unknown_kind_becomes_a_point(tmp_path, monkeypatch):
    md = make_lesson(tmp_path, texts(3))
    review_run(monkeypatch, section=section_json(), review=verdicts(missing=[{"t": "00:20", "kind": "weird", "text": "Odd"}]))
    assert "## Key points\n\n- (added) Odd [00:20]" in read(summarize.summarize(md))


def test_exchanges_can_be_fixed_dropped_and_added(tmp_path, monkeypatch):
    md = make_lesson(tmp_path, texts(12))
    qa = [qa_item("00:20", "Q zero?", "00:40", "A zero."), qa_item("01:20", "Q one?", "01:40", "A one."),
          qa_item("02:00", "Q two?", "02:20", "A two."), qa_item("02:40", "Q three?", "03:00", "A three."),
          qa_item("03:20", "Q four?", "03:40", "A four.")]
    review_run(monkeypatch, section=section_json(qa=qa), review=verdicts(
        {"id": 0, "verdict": "fix", "question": "New zero?", "answer": "New zero answer.", "answer_t": "01:00", "why": "w0"},
        {"id": 1, "verdict": "fix", "text": "A one fixed.", "why": "w1"},
        {"id": 2, "verdict": "fix", "answer": "", "why": "w2"},
        {"id": 3, "verdict": "fix", "answer": "A three fixed.", "answer_t": "00:20", "why": "w3"},
        {"id": 4, "verdict": "drop", "why": "w4"},
        missing_qa=[{"t": "00:40", "question": "Added Q?", "answer_t": "01:00", "answer": "Added A."},
                    {"t": "01:00", "question": "Added Q2?", "answer_t": "00:20", "answer": "Early answer."},
                    {"t": "01:40", "question": "Third added?", "answer_t": "", "answer": ""}]))
    out = summarize.summarize(md)
    text = read(out)
    assert "- **Q [00:20]** New zero?\n  **A [01:00]** New zero answer. (corrected)" in text
    assert "- **Q [01:20]** Q one?\n  **A [01:40]** A one fixed. (corrected)" in text
    assert "- **Q [02:00]** Q two?\n  **A** No clear answer in the recording. (corrected)" in text
    assert "- **Q [02:40]** Q three?\n  **A [03:00]** A three fixed. (corrected)" in text  # the earlier stamp is ignored
    assert "Q four?" not in text.split("## Corrections")[0]
    assert "- **Q [00:40]** (added) Added Q?\n  **A [01:00]** Added A." in text
    assert "- **Q [01:00]** (added) Added Q2?\n  **A** No clear answer in the recording." in text
    assert "Early answer." not in text and "Third added?" not in text  # only MISSING_QA_MAX are taken
    lines = corrections_of(text).splitlines()
    assert "- [00:20] corrected: w0" in lines and "- [03:20] removed: Q four? (w4)" in lines
    assert "- [00:40] added: Added Q?" in lines
    stored = {q["question"]: q for q in saved(out)["sections"][0]["qa"]}
    assert stored["Added Q2?"]["answer_t"] == "" and stored["Added Q2?"]["added"] is True
    assert [r["question"] for r in saved(out)["sections"][0]["removed"]] == ["Q four?"]


def test_a_wrong_speaker_answer_is_blanked(tmp_path, monkeypatch):
    md = make_lesson(tmp_path, texts(6))
    review_run(monkeypatch, section=section_json(qa=[qa_item("00:20", "Q?", "00:40", "Student words."),
                                                     qa_item("01:00", "Q2?")]),
               review=verdicts({"id": 0, "verdict": "wrong_speaker", "why": "The student says it."},
                               {"id": 1, "verdict": "wrong_speaker", "why": "Nothing to blank."}))
    out = summarize.summarize(md)
    text = read(out)
    assert "- **Q [00:20]** Q?\n  **A** No clear answer in the recording. (corrected)" in text
    assert "- **Q [01:00]** Q2?\n  **A** No clear answer in the recording.\n" in text
    assert [c["was"] for c in saved(out)["corrections"]] == ["Student words."]


def test_no_corrections_gives_the_none_line(tmp_path, monkeypatch):
    md = make_lesson(tmp_path, texts(6))
    review_run(monkeypatch, section=section_json([note("00:20", "A point")]))
    text = read(summarize.summarize(md))
    assert text.endswith(f"## Corrections ({DATE})\n\n- None. Every note matched the recording.\n")


def test_corrections_text_is_cut_and_ordered(tmp_path, monkeypatch):
    md = make_lesson(tmp_path, texts(6))
    long_text, long_why = "w" * 300, "y" * 300
    review_run(monkeypatch, section=section_json([note("01:00", "x" * 200), note("00:20", long_text)]),
               review=verdicts({"id": 0, "verdict": "drop", "why": long_why}, {"id": 1, "verdict": "fix", "text": "New"}))
    lines = corrections_of(read(summarize.summarize(md))).splitlines()
    assert lines[0] == '- [00:20] corrected: was "' + "w" * 97 + '..."'
    assert lines[1] == "- [01:00] removed: " + "x" * 117 + "... (" + "y" * 237 + "...)"


def test_principles_sit_between_the_summary_and_the_key_points(tmp_path, monkeypatch):
    md = make_lesson(tmp_path, texts(6))
    topics = {"topics": [{"title": "Topic A", "rules": ["Rule 1.", "Rule 2.", ""]}, {"title": "Topic B", "rules": ["Rule 3."]},
                         {"title": "Empty", "rules": []}, {"title": "", "rules": ["No title."]}]}
    script = review_run(monkeypatch, section=section_json([note("00:20", "A point", "point"), note("00:40", "Do it", "action")]),
                        principles=topics)
    out = summarize.summarize(md)
    text = read(out)
    assert ("## Summary\n\nScripted summary.\n\n"
            f"## {summarize.PRINCIPLES_HEADING}\n\nTopic A\n- Rule 1.\n- Rule 2.\n\nTopic B\n- Rule 3.\n\n"
            f"_Checked against the recording on {DATE} (one hearing)._\n\n## Key points\n") in text
    assert saved(out)["principles"] == [{"title": "Topic A", "rules": ["Rule 1.", "Rule 2."]},
                                        {"title": "Topic B", "rules": ["Rule 3."]}]
    sent = script.of("principles")[0]
    assert "[point] A point [00:20]" in sent and "[action] Do it [00:40]" in sent and "<answers>" in sent


@pytest.mark.parametrize("answer", ["garbage", RuntimeError("down"), {"topics": "x"}, {"no": "topics"}])
def test_a_bad_principles_answer_leaves_the_block_out(tmp_path, monkeypatch, answer):
    md = make_lesson(tmp_path, texts(6))
    review_run(monkeypatch, section=section_json([note("00:20", "A point")]), principles=answer)
    out = summarize.summarize(md)
    text = read(out)
    assert "Principles" not in text and "A point [00:20]" in text
    assert "## Summary\n\nScripted summary.\n\n_Checked against the recording on " + DATE + " (one hearing)._\n\n## Key points" in text
    assert saved(out)["principles"] == []


def test_principles_with_nothing_to_say_makes_no_call(tmp_path, monkeypatch):
    md = make_lesson(tmp_path, texts(3))
    script = review_run(monkeypatch, section=section_json())
    summarize.summarize(md)
    assert script.of("principles") == [] and len(script.of("review")) == 1
    assert summarize.principles("T", []) == []


def test_principles_are_cut_to_eight_topics_of_eight_rules(tmp_path, monkeypatch):
    md = make_lesson(tmp_path, texts(3))
    many = {"topics": [{"title": f"T{i}", "rules": [f"r{j}" for j in range(12)]} for i in range(12)]}
    review_run(monkeypatch, section=section_json([note("00:20", "A point")]), principles=many)
    found = saved(summarize.summarize(md))["principles"]
    assert len(found) == 8 and all(len(t["rules"]) == 8 for t in found)


def test_the_checked_line_names_the_hearings(tmp_path, monkeypatch):
    md = make_lesson(tmp_path, texts(6))
    review_run(monkeypatch, section=section_json([note("00:20", "A point")]))
    assert f"_Checked against the recording on {DATE} (one hearing)._" in read(summarize.summarize(md))
    write_second(md, [(2, "pehli second line")])
    assert f"_Checked against the recording on {DATE} (both hearings)._" in read(summarize.summarize(md))
    write_second(md, [])  # a file without lines is no second hearing
    assert "(one hearing)" in read(summarize.summarize(md))


def test_one_failed_review_gives_the_n_of_m_wording_and_that_part_is_verified(tmp_path, monkeypatch):
    md = make_lesson(tmp_path, texts(120))  # four parts
    count = {"n": 0}

    def review_answer(user):
        count["n"] += 1
        return RuntimeError("busy") if count["n"] == 2 else verdicts()

    script = review_run(monkeypatch, section=lambda user: section_json([note(first_stamp(user), "A point")]),
                        review=review_answer)
    out = summarize.summarize(md)
    text = read(out)
    assert f"_Checked against the recording on {DATE} (one hearing): 3 of 4 parts. The other parts were not reviewed._" in text
    assert len(script.of("verify")) == 1 and len(script.of("review")) == 4
    assert [s["reviewed"] for s in saved(out)["sections"]] == [True, False, True, True]
    assert saved(out)["reviewed"] == "some" and len(script.of("principles")) == 1


def test_claude_lost_in_the_middle_switches_to_verify(tmp_path, monkeypatch):
    md = make_lesson(tmp_path, texts(120))
    alive = {"ok": True}
    monkeypatch.setattr(llm, "review_state", lambda: "ok" if alive["ok"] else "unusable")
    monkeypatch.setattr(summarize, "today", lambda: DATE)

    def review_answer(user):
        alive["ok"] = False  # the key fails after the first part
        return verdicts()

    script = Script(monkeypatch, section=lambda user: section_json([note(first_stamp(user), "A point")]), review=review_answer)
    out = summarize.summarize(md)
    assert len(script.of("review")) == 1 and len(script.of("verify")) == 3 and script.of("principles") == []
    record = saved(out)
    assert record["reviewed"] == "some" and [s["reviewed"] for s in record["sections"]] == [True, False, False, False]
    assert "1 of 4 parts" in read(out) and record["principles"] == []


def test_claude_unusable_from_the_start_is_said_in_the_file(tmp_path, monkeypatch):
    md = make_lesson(tmp_path, texts(6))
    script = review_run(monkeypatch, "unusable", section=section_json([note("00:20", "A point")]))
    out = summarize.summarize(md)
    text = read(out)
    assert script.of("review") == [] and script.of("principles") == [] and len(script.of("verify")) == 1
    assert ("## Summary\n\nScripted summary.\n\n_Not reviewed against the recording: Claude was not available "
            "when these notes were made._\n\n## Key points") in text
    for word in ("Principles", "Corrections", "Checked against"):
        assert word not in text
    assert saved(out)["reviewed"] == "none" and saved(out)["corrections"] == []


def test_every_review_failing_while_claude_stays_usable(tmp_path, monkeypatch):
    md = make_lesson(tmp_path, texts(6))
    script = review_run(monkeypatch, section=section_json([note("00:20", "A point")]), review="garbage")
    out = summarize.summarize(md)
    text = read(out)
    assert "_Not reviewed against the recording: the review could not be completed._\n\n## Key points" in text
    assert "Corrections" not in text and script.of("principles") == [] and len(script.of("verify")) == 1
    assert saved(out)["reviewed"] == "none"


def test_the_review_call_holds_ids_lines_terms_and_the_second_hearing_only_when_there_is_one(tmp_path, monkeypatch):
    md = make_lesson(tmp_path, texts(6))
    (tmp_path / "notes" / "C" / "glossary.txt").write_text("Semrush\n", encoding="utf-8")
    script = review_run(monkeypatch, section=section_json([note("00:20", "A point", "step")],
                                                          qa=[qa_item("00:40", "Q?", "01:00", "A.")]))
    summarize.summarize(md)
    user = script.of("review")[0]
    assert user.startswith("Lesson title: Lesson\nGlossary terms (spell them exactly like this): Semrush\n\n<lines>\n[00:00] Line 0")
    assert '"id": 0, "type": "note", "kind": "step", "t": "00:20", "text": "A point"' in user
    assert '"id": 1, "type": "qa", "t": "00:40", "question": "Q?", "answer_t": "01:00", "answer": "A."' in user
    assert "<second_hearing>" not in user and script.systems_of("review") == [summarize.REVIEW_SYSTEM]
    write_second(md, [(2, "pehli second line")])
    script = review_run(monkeypatch, section=section_json())  # a part with no items still gets a review
    summarize.summarize(md)
    user = script.of("review")[0]
    assert "<items>\n[]\n</items>" in user and user.endswith("[00:02] pehli second line\n</second_hearing>")
    assert script.systems_of("review") == [summarize.review_system(True)]


def test_the_review_record_has_the_new_keys(tmp_path, monkeypatch):
    md = make_lesson(tmp_path, texts(6))
    review_run(monkeypatch, section=section_json([note("00:20", "Wrong")]),
               review=verdicts({"id": 0, "verdict": "fix", "text": "Right", "why": "w"}),
               principles={"topics": [{"title": "T", "rules": ["R."]}]})
    record = saved(summarize.summarize(md))
    assert list(record)[:len(PLAIN_ORDER)] == list(PLAIN_ORDER)
    assert record["reviewed"] == "all" and record["reviewer"] == "fake" and record["reviewed_on"] == DATE
    assert [c["kind"] for c in record["corrections"]] == ["corrected"] and record["principles"] == [{"title": "T", "rules": ["R."]}]
    section = record["sections"][0]
    assert section["reviewed"] is True and section["verified"] is True and len(section["corrections"]) == 1
    assert section["removed"] == []


def test_a_part_whose_writer_failed_still_carries_the_review_keys(tmp_path, monkeypatch):
    md = make_lesson(tmp_path, texts(120))
    answers = iter(["garbage", "garbage"])  # the first part fails twice, then the others answer
    review_run(monkeypatch, section=lambda user: next(answers, None) or section_json([note(first_stamp(user), "A point")]))
    sections = saved(summarize.summarize(md))["sections"]
    assert [s["ok"] for s in sections] == [False, True, True, True]
    assert sections[0]["reviewed"] is False and sections[0]["corrections"] == [] and sections[0]["removed"] == []


def test_the_fake_engine_runs_the_whole_review_offline(tmp_path, monkeypatch):
    monkeypatch.setenv("ATB_FAKE_REVIEW", "1")
    t = texts(9)
    t[3] = "Line 3 FIXME claim"
    t[6] = "Line 6 INVENTED claim"
    out = summarize.summarize(make_lesson(tmp_path, t))
    text = read(out)
    assert "Line 3 FIXED claim (corrected) [01:00]" in text and "FIXME" not in text
    assert "## Principles and tips" in text and "- Fake rule one." in text and "INVENTED" not in text.split("## Corrections")[0]
    assert "- [01:00] corrected: fake fix" in text and "- [02:00] removed: Line 6 INVENTED claim (fake drop)" in text
    assert saved(out)["reviewer"] == "fake" and saved(out)["reviewed"] == "all"


def test_the_fake_review_answers():
    items = [{"id": 0, "type": "note", "text": "a FIXME b"}, {"id": 1, "type": "note", "text": "INVENTED"},
             {"id": 2, "type": "note", "text": "WRONGSPEAKER"}, {"id": 3, "type": "note", "text": "fine"},
             {"id": 4, "type": "qa", "question": "q", "answer": "FIXME"}]
    data = json.loads(llm.chat("s", f"<items>{json.dumps(items)}</items>", purpose="review"))
    assert data["missing"] == [] and data["missing_qa"] == []
    assert data["items"] == [{"id": 0, "verdict": "fix", "text": "a FIXED b", "why": "fake fix"},
                             {"id": 1, "verdict": "drop", "why": "fake drop"},
                             {"id": 2, "verdict": "wrong_speaker", "why": "fake wrong speaker"},
                             {"id": 3, "verdict": "ok"},
                             {"id": 4, "verdict": "fix", "answer": "FIXED", "why": "fake fix"}]
    assert json.loads(llm.chat("s", "u", purpose="principles"))["topics"][0]["rules"] == ["Fake rule one.", "Fake rule two."]


def test_bad_review_entries_are_ignored_without_an_error(tmp_path, monkeypatch):
    md = make_lesson(tmp_path, texts(6))
    review_run(monkeypatch, section=section_json([note("00:20", "Note A"), note("00:40", "Note B")]),
               review=verdicts({"id": 0, "verdict": "fix", "text": "Note A fixed", "why": "w"},
                               {"id": 0, "verdict": "drop", "why": "second entry"},
                               {"id": "x", "verdict": "drop"}, {"id": 99, "verdict": "drop"}, {"id": -1, "verdict": "drop"},
                               {"id": None, "verdict": "drop"}, "junk", 7, {"verdict": "drop"},
                               {"id": 1, "verdict": "banana"}))
    out = summarize.summarize(md)
    text = read(out)
    assert "Note A fixed (corrected) [00:20]" in text and "- Note B [00:40]" in text
    assert len(saved(out)["corrections"]) == 1 and saved(out)["sections"][0]["removed"] == []


def test_a_review_also_sees_the_first_lines_of_the_next_part(tmp_path, monkeypatch):
    md = make_lesson(tmp_path, texts(100))  # 20 s a line: cut into several parts
    script = review_run(monkeypatch, section=lambda user: section_json([note(first_stamp(user), "A note")]))
    out = summarize.summarize(md)
    reviews = script.of("review")
    parts = saved(out)["sections"]
    assert len(reviews) == len(parts) > 2
    for user, part, following in zip(reviews, parts, parts[1:]):
        block = user.split("<after>\n")[1].split("\n</after>")[0].splitlines()
        assert block[0].startswith(f"[{writer.fmt_ts(following['start'])}] ")  # it starts where the next part starts
        assert len(block) <= 6 and block[0] not in user.split("<lines>")[1].split("</lines>")[0]
    assert "<after>" not in reviews[-1]  # nothing follows the last part
    assert all("<after>" not in u for u in script.of("notes"))  # only the review gets it


def test_a_null_answer_in_a_fix_does_not_blank_the_answer(tmp_path, monkeypatch):
    md = make_lesson(tmp_path, texts(6))
    review_run(monkeypatch, section=section_json(qa=[qa_item("00:20", "Old question?", "00:40", "The answer.")]),
               review=verdicts({"id": 0, "verdict": "fix", "question": "New question?", "answer": None, "why": "w"}))
    text = read(summarize.summarize(md))
    assert "- **Q [00:20]** New question?\n  **A [00:40]** The answer. (corrected)" in text


def test_a_review_answer_that_cannot_be_applied_falls_back_to_verify(tmp_path, monkeypatch):
    md = make_lesson(tmp_path, texts(6))
    script = review_run(monkeypatch, section=section_json([note("00:20", "Note A"), note("00:40", "Note B")]),
                        review=verdicts({"id": 0, "verdict": "fix", "text": "Half applied", "why": "w"}))

    def broken(data, lines, notes, qa, gloss):
        notes[0]["text"] = "Half applied"  # changes its copy, then fails
        raise RuntimeError("cannot apply")

    monkeypatch.setattr(summarize, "apply_review", broken)
    out = summarize.summarize(md)
    text = read(out)
    assert "- Note A [00:20]" in text and "Half applied" not in text  # nothing of the failed answer is kept
    assert len(script.of("verify")) == 1 and saved(out)["sections"][0]["reviewed"] is False
    assert "_Not reviewed against the recording: the review could not be completed._" in text


def test_a_recording_with_no_speech_is_not_a_review_run(tmp_path, monkeypatch):
    md = make_lesson(tmp_path, [])
    script = review_run(monkeypatch, section=section_json())
    out = summarize.summarize(md)
    assert script.calls == [] and "Not reviewed" not in read(out) and set(saved(out)) == PLAIN_KEYS


def test_the_command_line_reports_the_review(tmp_path):
    md = make_lesson(tmp_path / "data", texts(9))
    env = {"ATB_NOTES": "fake", "ATB_FAKE_REVIEW": "1", "ATB_APP_DIR": str(tmp_path / "app"), "PATH": "/usr/bin:/bin"}
    r = subprocess.run([sys.executable, str(ROOT / "addons" / "notes" / "make_notes.py"), str(md)], cwd=tmp_path, env=env,
                       capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
    lines = r.stdout.strip().splitlines()
    assert lines[0] == "01-Lesson.md -> 01-Lesson-notes.md"
    assert lines[1] == "  reviewed by fake: 1 of 1 parts, 0 corrections" and len(lines) == 2


def test_the_command_line_says_when_nothing_was_reviewed(tmp_path):
    md = make_lesson(tmp_path / "data", texts(9))
    env = {"ATB_NOTES": "fake", "ATB_FAKE_REVIEW": "1", "ATB_NOTES_REVIEW": "0", "ATB_APP_DIR": str(tmp_path / "app"),
           "PATH": "/usr/bin:/bin"}
    r = subprocess.run([sys.executable, str(ROOT / "addons" / "notes" / "make_notes.py"), str(md)], cwd=tmp_path, env=env,
                       capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
    assert r.stdout.strip() == "01-Lesson.md -> 01-Lesson-notes.md"  # a plain run prints nothing more
    assert "Principles" not in md.with_name("01-Lesson-notes.md").read_text(encoding="utf-8")


def test_today_is_a_plain_english_date():
    import datetime
    d = datetime.date.today()
    assert summarize.today() == f"{d.day} {summarize.MONTHS[d.month - 1]} {d.year}"
    assert len(summarize.MONTHS) == 12 and summarize.MONTHS[11] == "Dec"
