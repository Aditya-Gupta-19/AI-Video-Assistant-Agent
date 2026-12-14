"""F4 gate: passages, hybrid retrieval (real local embeddings), grounded answers, API behaviour."""
import pytest

from app.db import queue
from app.db.pool import get_pool
from app.qa import stages as Q
from app.worker.runner import JobCtx
from tests.test_f3_summarize import MEETING

FILLER = [
    "Now for something completely different, let us talk about the garden behind the office building.",
    "The tomatoes need watering twice a week and the roses should be pruned in early spring.",
    "Our neighbour keeps bees, and the honey harvest last summer was the best anyone remembers.",
    "In football news, the local team won three nil on Saturday with two goals from the left winger.",
    "The coach said the defence was the real hero of the match and praised the young goalkeeper.",
    "Finally, the canteen will serve vegetable soup on Tuesday and pasta with mushrooms on Thursday.",
    "Please remember to bring your own mug because the paper cups have been discontinued for good.",
    "The parking lot will be closed for resurfacing next weekend so plan to use the street instead.",
]


def long_transcript():
    t, segs = 0.0, []
    for text in [m[1] for m in MEETING[:-1]] + FILLER:
        segs.append({"start": t, "end": t + 5.0, "text": text})
        t += 5.0
    return segs


def indexed_job(segments):
    job_id = queue.enqueue({})
    ctx = JobCtx(job=queue.get_job(job_id), workdir=None)
    ctx.results["merge"] = {"segments": segments}
    return job_id, ctx


def finish(job_id, segments):
    queue.save_result(job_id, "merge", {"segments": segments})
    queue.save_result(job_id, "reduce", {"title": "T", "summary": "S"})
    queue.finish(job_id)


def test_make_passages_overlap_by_one_segment_and_cover_everything():
    segs = [{"start": i, "end": i + 1, "text": "word " * 30} for i in range(7)]
    ps = Q.make_passages(segs, words=70)
    assert [[s["start"] for s in p] for p in ps] == [[0, 1, 2], [2, 3, 4], [4, 5, 6]]
    assert {s["start"] for p in ps for s in p} == set(range(7))


def test_make_passages_single_segment_and_empty():
    assert Q.make_passages([]) == []
    assert len(Q.make_passages([{"start": 0, "end": 1, "text": "x " * 200}])) == 1


def test_index_is_idempotent_and_rows_vanish_with_the_job():
    segs = long_transcript()
    job_id, ctx = indexed_job(segs)
    first = Q.index_stage(ctx)
    again = Q.index_stage(ctx)  # a restarted job re-runs the stage

    def count():
        with get_pool().connection() as conn:
            return conn.execute("SELECT count(*) AS n FROM passages WHERE job_id=%s", (job_id,)).fetchone()["n"]

    assert first == again and count() == first["passages"] > 3
    with get_pool().connection() as conn:
        conn.execute("DELETE FROM jobs WHERE id=%s", (job_id,))
    assert count() == 0


@pytest.mark.parametrize("question, must_contain", [
    ("Who will write the incident report?", "Priya"),           # keyword and meaning both match
    ("How long was the checkout service offline?", "40 minutes"),  # meaning only: "offline" is not in the text
    ("What are we doing about the connection pool?", "double the database connection pool"),
    ("Who is responsible for load testing?", "Marcus"),
    ("When does the canteen serve soup?", "vegetable soup"),
])
def test_retrieval_puts_the_answer_passage_in_the_top_results(question, must_contain):
    job_id, ctx = indexed_job(long_transcript())
    Q.index_stage(ctx)
    text = " ".join(r["text"] for r in Q.retrieve(job_id, question))
    assert must_contain in text


def test_retrieval_does_not_mix_embedding_models(monkeypatch):
    job_id, ctx = indexed_job(long_transcript())
    Q.index_stage(ctx)
    monkeypatch.setattr(Q.settings, "embed_model", "some/other-model")
    # A question sharing no words with the text can only be answered by the vector leg, which must be empty.
    assert Q.retrieve(job_id, "xyzzy plugh") == []
    assert Q.retrieve(job_id, "xyzzy plugh incident")  # full-text still works: it does not use embeddings
