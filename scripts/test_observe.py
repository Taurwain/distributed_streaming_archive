"""Offline regression tests. Run python3 -B -m unittest discover -s scripts -p test_observe.py"""
import unittest

if __package__:
    from .observe import _pod, _request, _summary
else:
    from observe import _pod, _request, _summary


POD = dict(name="delivery-a", video="a", req=.1, ready=True, terminating=False)
CONTROL = dict(name="control", req=.25, ready=True, terminating=False)


def stats(t, seconds, mem=100):
    return dict(cpu_t=t, cpu_ns=int(seconds * 1e9), mem=mem)


def row(t, pods, readings=None, events=()):
    return dict(t=t, pods=pods, stats=readings or {}, events=events, errors=[])


class Tests(unittest.TestCase):
    def test_partial_window_and_slow_kubelet(self):
        pods = {"d": POD, "c": CONTROL}
        old = {"d": stats(0, 100), "c": stats(0, 10)}
        new = {"d": stats(4, 102, 300), "c": stats(4, 11)}
        rows = [row(0, pods, old), row(2, pods, old), row(4, pods, new)]
        r = _summary(rows, 1, 3)
        self.assertTrue(r["valid"])
        self.assertAlmostEqual(r["pod_s"], 2)
        self.assertAlmostEqual(r["cpu_req_s"], .2)
        self.assertAlmostEqual(r["system_cpu_req_s"], .7)
        self.assertAlmostEqual(r["cpu_actual_s"], 1)
        self.assertAlmostEqual(r["system_cpu_actual_s"], 1.5)
        self.assertEqual(r["memory_avg_bytes"], 100)
        self.assertEqual(r["memory_max_bytes"], 100)

    def test_lifetime_includes_warming_and_terminating(self):
        events = [(0.2, "p", dict(POD, ready=False)), (0.8, "p", POD),
                  (1.3, "p", dict(POD, ready=False, terminating=True)), (1.9, "p", None)]
        result = _summary([row(0, {}), row(2, {}, events=events)], 0, 2)
        self.assertAlmostEqual(result["pod_s"], 1.7)
        self.assertAlmostEqual(result["ready_s"], .5)
        self.assertAlmostEqual(result["terminating_s"], .6)
        self.assertAlmostEqual(result["cpu_req_s"], .17)

    def test_p5_short_pod_and_grace(self):
        rows = [row(0, {}), row(2, {"p": POD}, events=[(.5, "p", POD)]),
                row(4, {"p": POD})]
        r = _summary(rows, 0, 4)
        self.assertTrue(r["valid"])
        self.assertEqual(r["short_pods_missing_stats"], 1)
        self.assertEqual(r["pod_s"], 3.5)
        rows.append(row(6, {"p": POD}))
        self.assertFalse(_summary(rows, 0, 6)["valid"])
        rows[-1]["stats"]["p"] = stats(5.5, 1)
        r = _summary(rows, 0, 4)
        self.assertAlmostEqual(r["cpu_actual_s"], .7)
        self.assertEqual(r["pod_s"], 3.5)

    def test_missing_and_reset_are_not_zero_demand(self):
        rows = [row(0, {"p": POD}, {"p": stats(0, 2)}),
                row(2, {"p": POD}, {"p": stats(2, 1)})]
        self.assertFalse(_summary(rows, 0, 2)["valid"])
        rows[1]["stats"]["p"] = stats(2, 3)
        self.assertFalse(_summary(rows, -1, 2)["valid"])
        rows[1]["errors"].append("stats:TimeoutExpired")
        self.assertFalse(_summary(rows, 0, 2)["valid"])
        self.assertFalse(_summary([row(0, {}), row(6, {})], 0, 6)["valid"])

    def test_memory_is_sum_over_live_delivery_pods(self):
        pods = {"a": POD, "b": POD}
        rows = [row(0, pods, {"a": stats(0, 0), "b": stats(0, 0, 200)}),
                row(2, pods, {"a": stats(2, 1), "b": stats(2, 1, 400)}),
                row(4, pods, {"a": stats(4, 2), "b": stats(4, 2)})]
        r = _summary(rows, 1, 4)
        self.assertEqual(r["memory_max_bytes"], 500)
        self.assertAlmostEqual(r["memory_avg_bytes"], 1300/3)

    def test_filtered_fields_and_cpu_quantities(self):
        def container(q):
            return {"resources": {"requests": {"cpu": q}}, "env": ["private"]}
        spec = dict(containers=[container("100m"), container("250000u")],
                    initContainers=[container("0.5")], overhead={"cpu": "10m"})
        self.assertAlmostEqual(_request(spec), .51)
        p = _pod(dict(metadata={"name": "delivery-b", "labels": {"app": "delivery",
                      "video_id": "b"}, "deletionTimestamp": "future"}, spec=spec))
        self.assertEqual(p["video"], "b")
        self.assertTrue(p["terminating"])
        self.assertFalse(p["ready"])
        self.assertNotIn("private", str(p))


if __name__ == "__main__":
    unittest.main()
