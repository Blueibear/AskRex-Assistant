"""Synthetic tests for the opt-in voice diagnosis."""

import pytest

from rex.doctor import CheckResult, Status


@pytest.mark.parametrize(
    ("failed", "hypothesis", "discriminating_check"),
    [
        (
            "Audio Input",
            "Microphone selection or access may be blocking capture",
            "Windows input level",
        ),
        (
            "STT Backend",
            "A local speech-to-text backend may be unavailable",
            "installed Voice runtime",
        ),
        (
            "Audio Output",
            "Output selection or access may be blocking playback",
            "Windows output test",
        ),
    ],
)
def test_opt_in_voice_diagnosis_uses_observations_without_details(
    capsys, monkeypatch, failed, hypothesis, discriminating_check
):
    from rex import cli, doctor

    for function, name in [
        ("check_audio_input_device", "Audio Input"),
        ("check_stt_backend", "STT Backend"),
        ("check_audio_output_device", "Audio Output"),
    ]:
        result = CheckResult(
            name, Status.ERROR if name == failed else Status.OK, "private value", "fixture secret"
        )
        monkeypatch.setattr(doctor, function, lambda observed=result: observed)
    args = cli.create_parser().parse_args(["doctor", "--diagnose-voice"])
    assert args.func(args) == 1
    report = capsys.readouterr().out
    assert f"{failed}: error" in report
    assert report.count("Hypothesis:") == 1
    assert hypothesis in report
    assert discriminating_check in report
    assert "private value" not in report
    assert "fixture secret" not in report


@pytest.mark.parametrize("input_status", [Status.OK, Status.INFO, None])
def test_voice_diagnosis_distinguishes_skipped_checks_from_observed_faults(
    capsys, monkeypatch, input_status
):
    from rex import doctor

    def check_input():
        if input_status is None:
            raise OSError("private probe error")
        return CheckResult("Audio Input", input_status, "synthetic input")

    monkeypatch.setattr(doctor, "check_audio_input_device", check_input)
    monkeypatch.setattr(
        doctor, "check_stt_backend", lambda: CheckResult("STT Backend", Status.OK, "available")
    )
    monkeypatch.setattr(
        doctor,
        "check_audio_output_device",
        lambda: CheckResult("Audio Output", Status.OK, "available"),
    )
    available = input_status is Status.OK
    assert doctor.run_voice_diagnosis() == (0 if available else 2)
    report = capsys.readouterr().out
    assert ("Audio Input: available" if available else "Audio Input: inconclusive") in report
    assert "Hypothesis:" not in report
    assert "end-to-end" in report
    assert "private probe error" not in report


def test_voice_diagnosis_cannot_replace_release_gate(capsys, monkeypatch):
    from rex import cli, doctor

    def unexpected_probe():
        pytest.fail("voice diagnosis must not substitute for the release gate")

    monkeypatch.setattr(doctor, "run_voice_diagnosis", unexpected_probe)
    args = cli.create_parser().parse_args(["doctor", "--diagnose-voice", "--release-gate"])
    assert args.func(args) == 2
    assert "release gate separately" in capsys.readouterr().err


@pytest.mark.parametrize(
    ("answer", "evidence", "next_step"),
    [
        ("yes", "Windows received microphone input", "check AskRex capture and transcription"),
        (
            "no",
            "The input meter stayed flat",
            "check the selected device, mute and microphone access",
        ),
        ("skip", "No follow-up observation recorded", None),
        ("private unexpected value", "No follow-up observation recorded", None),
        (None, "No follow-up observation recorded", None),
    ],
)
def test_voice_follow_up_updates_the_same_case_from_the_reported_result(
    capsys, monkeypatch, answer, evidence, next_step
):
    from rex import cli, doctor

    monkeypatch.setattr(
        doctor,
        "check_audio_input_device",
        lambda: CheckResult("Audio Input", Status.ERROR, "fixture private input"),
    )
    monkeypatch.setattr(
        doctor, "check_stt_backend", lambda: CheckResult("STT Backend", Status.OK, "available")
    )
    monkeypatch.setattr(
        doctor,
        "check_audio_output_device",
        lambda: CheckResult("Audio Output", Status.OK, "available"),
    )
    prompts = []

    def read(prompt):
        prompts.append(prompt)
        if answer is None:
            raise EOFError
        return answer

    monkeypatch.setattr("builtins.input", read)
    args = cli.create_parser().parse_args(["doctor", "--diagnose-voice", "--voice-follow-up"])
    assert args.func(args) == 1
    report = capsys.readouterr().out
    assert "Observed Audio Input: error" in report
    assert evidence in report
    if next_step:
        assert "Reported follow-up" in report
        assert next_step in report
    assert prompts == ["Did the Windows input meter move when you spoke? [yes/no/skip] "]
    assert "private unexpected value" not in report


def test_voice_follow_up_requires_explicit_voice_diagnosis(capsys):
    from rex import cli

    args = cli.create_parser().parse_args(["doctor", "--voice-follow-up"])
    assert args.func(args) == 2
    assert "requires --diagnose-voice" in capsys.readouterr().err
