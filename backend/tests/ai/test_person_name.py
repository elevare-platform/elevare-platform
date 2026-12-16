"""A candidate's name is a person's name or nothing: never a job title, a degree or an address."""

import pytest

from app.core.cv_pipeline.person_name import clean_name, is_written_in
from app.modules.admin.models import AuditLog
from app.modules.ai.models import ParsedCVSubmission
from scripts import clean_cv_names as script
from tests.ai.anthropic_fakes import anthropic_service, extraction, fake_client
from tests.ai.test_layer8_merger import REAL_JOB, make_merge_inputs, merge_and_score
from tests.conftest import make_admin


@pytest.mark.parametrize(
    ("raw", "name"),
    [
        # Seen on production, 2026-12-16.
        ("ITODO JOSEPH OCHE\nN24 Iorvihi Street", "ITODO JOSEPH OCHE"),
        ("MOHAMMED LAWAL FASHOLA\n", "MOHAMMED LAWAL FASHOLA"),
        # Other things stuck to a name.
        ("Amaka\nObi", "Amaka Obi"),
        ("Curriculum Vitae of Amaka Obi", "Amaka Obi"),
        ("Name: Amaka  Obi", "Amaka Obi"),
        ("Engr. Amaka Obi, B.Sc, MBA", "Amaka Obi"),
        ("Amaka Obi Email:", "Amaka Obi"),
        # Real names that must come through untouched.
        ("OBI, Amaka", "OBI, Amaka"),
        ("Olúwáṣeun Adébáyọ̀", "Olúwáṣeun Adébáyọ̀"),
        ("Chidi O'Brien-Eze", "Chidi O'Brien-Eze"),
        ("Grace King Bishop", "Grace King Bishop"),
        ("Tobi", "Tobi"),
    ],
)
def test_a_name_is_kept_and_tidied(raw, name):
    assert clean_name(raw) == name


@pytest.mark.parametrize(
    "raw",
    [
        None,
        "",
        " \n ",
        "Mphil",
        "Head, Supply Chain Management",
        "CURRICULUM VITAE",
        "Project Manager",
        "12 Allen Avenue",
        "amaka@example.com",
        "University of Lagos",
        "***",
        "A b c d e f g h",
        "x" * 101,
    ],
)
def test_what_is_not_a_name_is_nothing(raw):
    assert clean_name(raw) is None


def test_a_job_title_is_never_the_name():
    assert clean_name("Head of Growth", not_these=("head of  growth", None)) is None


def test_a_name_must_be_written_in_the_cv():
    assert is_written_in("Amaka Obi", "A M A K A  O B I\nSales") is True
    assert is_written_in("John Doe", "Amaka Obi\nSales") is False


def merged(*, text="Amaka Obi\nSales Manager", guess="Palmgroove", **llm):
    deterministic, taxonomy, nlp_result, llm_result, text_result, lang_result = make_merge_inputs()
    nlp_result.full_name = guess
    text_result.text = text
    for key, value in llm.items():
        setattr(llm_result, key, value)
    return merge_and_score(deterministic, taxonomy, nlp_result, llm_result, text_result, lang_result)


def test_the_name_the_model_read_beats_the_guess():
    result = merged(answered=True, full_name="Amaka Obi")

    assert result.full_name == "Amaka Obi"
    assert result.field_confidence["full_name"] == "high"


def test_no_name_in_the_cv_means_no_name_not_the_guess_or_the_job_title():
    result = merged(answered=True, full_name=None, current_title="Sales Manager")

    assert result.full_name is None
    assert result.field_confidence["full_name"] == "not_found"


def test_a_name_that_is_not_in_the_cv_is_not_believed():
    assert merged(answered=True, full_name="John Doe").full_name is None


def test_a_job_title_given_as_the_name_is_refused():
    titled = {**REAL_JOB, "title": "Head of Growth"}
    result = merged(
        text="Head of Growth", answered=True, full_name="Head of Growth", work_history=[titled]
    )

    assert result.full_name is None


def test_without_a_usable_reply_the_guess_needs_two_words():
    assert merged(answered=False, guess="Amaka Obi\n12 Allen Avenue").full_name == "Amaka Obi"
    assert merged(answered=False, guess="Palmgroove").full_name is None
    assert merged(answered=False, guess=None, current_title="Sales Manager").full_name is None


@pytest.mark.asyncio
async def test_the_model_is_asked_for_the_name():
    client = fake_client(extraction(full_name="Amaka Obi"))

    result = await anthropic_service(client).extract_cv_data({}, full_text="Amaka Obi")

    sent = client.messages.create.call_args.kwargs
    assert "full_name" in sent["output_config"]["format"]["schema"]["required"]
    assert (result.answered, result.full_name) == (True, "Amaka Obi")


@pytest.mark.asyncio
async def test_a_cut_off_reply_does_not_count_as_an_answer():
    client = fake_client(extraction(full_name="Amaka Obi"), stop_reason="max_tokens")

    assert (await anthropic_service(client).extract_cv_data({})).answered is False


# ── The clean-up of names already saved ──────────────────────────────────────


async def saved(db_session, name, **parsed):
    submission = ParsedCVSubmission(
        filename="cv.pdf",
        parse_status="completed",
        cv_text_hash="names",
        parsed_data={"full_name": name, "skills": ["Excel"], **parsed},
    )
    db_session.add(submission)
    await db_session.flush()
    return submission


@pytest.mark.asyncio
async def test_the_clean_up_tidies_removes_and_leaves_alone(db_session, monkeypatch):
    monkeypatch.setattr(script, "BATCH", 2)  # more than one batch
    address = await saved(db_session, "ITODO JOSEPH OCHE\nN24 Iorvihi Street")
    title = await saved(db_session, "Head of Growth", work_history=[{"title": "Head of Growth"}])
    place = await saved(db_session, "Palmgroove", work_history=None)
    good = await saved(db_session, "Amaka Obi")
    corrected = await saved(db_session, "Mphil")
    admin = make_admin()
    db_session.add(admin)
    await db_session.flush()
    db_session.add(
        AuditLog(
            admin_id=admin.id,
            action="CV_FIELDS_EDITED",
            target_type="cv_submission",
            target_id=corrected.id,
            log_metadata={"before": {}, "after": {"full_name": "Mphil"}},
        )
    )
    await db_session.flush()
    everyone = (address, title, place, good, corrected)
    read_at = address.updated_at

    async def names():
        for submission in everyone:
            await db_session.refresh(submission)
        return [submission.parsed_data["full_name"] for submission in everyone]

    before = await names()
    report = await script.clean(db_session, apply=False)
    assert await names() == before
    assert report[script.TIDIED] >= 1 and report[script.REMOVED] >= 1

    done = await script.clean(db_session, apply=True)

    assert done == report
    assert await names() == ["ITODO JOSEPH OCHE", None, "Palmgroove", "Amaka Obi", "Mphil"]
    assert address.parsed_data["full_name_before_cleanup"] == "ITODO JOSEPH OCHE\nN24 Iorvihi Street"
    assert address.parsed_data["skills"] == ["Excel"]
    assert address.updated_at == read_at  # its matching data is not made again

    again = await script.clean(db_session, apply=True)
    assert again[script.TIDIED] == again[script.REMOVED] == 0


def test_the_clean_up_needs_a_yes():
    assert script.main(["--apply"]) == 2
