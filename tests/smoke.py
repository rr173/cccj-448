"""A narrated end-to-end walkthrough, printed as it runs.

  python3 -m tests.smoke
"""
import json
import os
import tempfile
import threading
import urllib.error
import urllib.request

from app.server import WorkshopServer
from tests.helpers import Client, setup_world, make_people, make_guardians, seed_root


def show(title, payload):
    print(f"\n== {title}")
    print(json.dumps(payload, indent=2, ensure_ascii=False)[:1400])


def main():
    tmp = tempfile.mkdtemp()
    state = os.path.join(tmp, "workshop.json")
    srv = WorkshopServer(("127.0.0.1", 0), state)
    port = srv.server_address[1]
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    c = Client(f"http://127.0.0.1:{port}")
    store = srv.store

    try:
        setup_world(c, steps=3)
        make_people(c, "learner", "assistant")
        make_guardians(c, "master")
        seed_root(c, store, "master")
        show("curriculum", c.get("/categories/cat-A")[1])

        _, s1 = c.post("/sessions", {"student_id": "learner", "step_id": "a1",
                                     "station_id": "st-low", "guardian_id": "master",
                                     "start": "2026-01-01T09:00:00Z"}, 201)
        c.post(f"/sessions/{s1['id']}/move",
               {"station_id": "st-low2", "at": "2026-01-01T09:10:00Z"}, 200)
        c.post(f"/sessions/{s1['id']}/finish", {"end": "2026-01-01T09:35:00Z"}, 200)
        show("first step (moved station before any work)",
             c.get(f"/sessions/{s1['id']}")[1])

        for step, h in (("a2", 10), ("a3", 11)):
            _, s = c.post("/sessions", {"student_id": "learner", "step_id": step,
                                        "station_id": "st-low", "guardian_id": "master",
                                        "start": f"2026-01-01T{h:02d}:00:00Z"}, 201)
            c.post(f"/sessions/{s['id']}/finish",
                   {"end": f"2026-01-01T{h:02d}:35:00Z"}, 200)

        _, q = c.post("/guardians/learner/qualifications", {"category_id": "cat-A"}, 201)
        show("qualification issued", q)

        master_q = [x for x in store.qualifications.values() if x["person_id"] == "master"][0]
        show("retroactive invalidation of the master credential",
             c.post(f"/qualifications/{master_q['id']}/invalidate",
                    {"reason": "credential was never issued"}, 200)[1])
        show("learner trace after cascade", c.get(f"/trace/{q['id']}")[1])

        make_guardians(c, "assistant")
        seed_root(c, store, "assistant", granted="2025-01-01T00:00:00Z")
        repaired = []
        for step_id, rid in store.qualifications[q["id"]]["records"].items():
            rec = store.sessions[rid]
            start = store.step(step_id).get("start")
            s_iso = rec["segments"][0]["start"].strftime("%Y-%m-%dT%H:%M:%SZ")
            e_iso = rec["segments"][-1]["end"].strftime("%Y-%m-%dT%H:%M:%SZ")
            code, ev = c.post(f"/records/{rid}/evidence",
                              {"witness_id": "assistant", "start": s_iso, "end": e_iso,
                               "present": True, "confirm": True,
                               "statement": "present for the whole practical"})
            repaired.append((rid, code, ev.get("id")))
        show("assistant supplies an independent confirmation for every step",
             repaired)
        show("restoration after repair",
             c.post(f"/qualifications/{q['id']}/restore", {}, 200)[1])
        show("final state", c.post("/reverify", {}, 200)[1])
    finally:
        srv.shutdown()
        srv.server_close()


if __name__ == "__main__":
    main()
