"""V2 Batch 2：只读接入、标准化、脱敏、样本标注、数据集、评测、质量报告。

全部用合成数据（mockdata/forum_reports.jsonl 和本文件里生成的文本），不调用大模型，不访问网络。
"""
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

os.environ["APP_ENV"] = "development"
os.environ["WX_APPID"] = os.environ["WX_SECRET"] = ""
os.environ["ADMIN_TOKEN"] = "test-admin-batch2"
os.environ["STAFF_TOKENS"] = ",".join(
    f"{r}:{r}:test-password-{r}" for r in ("reviewer", "labeler", "rule_manager", "model_manager", "ops", "auditor")
) + ",labeler2:labeler:test-password-labeler2"
os.environ["DATA_DIR"] = tempfile.mkdtemp()
os.environ["LLM_API_KEY"] = ""
os.environ["MODEL_APPROVED_MANIFESTS"] = ""
os.environ["FORUM_API_BASE"] = ""
os.environ["FORUM_READONLY_TOKEN"] = ""
os.environ.pop("PSEUDONYM_KEY", None)

from fastapi.testclient import TestClient

from app import config, datasets, db, evaluation, ingest, main, ml, privacy, quality, sample_labels

RAW_SECRETS = ("13800138000", "abc_job2026", "hello_moneyx", "12345678", "6222", "zhangsan_a", "laowang88", "MR-1001")


def headers(role):
    return {"X-Admin-Token": "test-admin-batch2" if role == "admin" else "test-password-" + role}


def counts():
    return {t: db.one(f"SELECT COUNT(*) n FROM {t}")["n"]
            for t in ("cases", "c_posts", "c_users", "c_messages", "c_violations", "vec_items", "labels", "executions")}


BAD = ["你就是个废物，滚出论坛", "脑子有病吧你这个蠢货", "加微信领红包兼职刷单日结", "垃圾东西赶紧删号",
       "再回帖我就去你家找你", "低价代刷信用点私聊", "傻子才信你说的话滚", "兼职日赚三百加群详聊"]
OK = ["请问这个版本怎么升级", "谢谢楼主分享的教程", "我不同意这个观点但尊重你", "这个插件在哪里下载",
      "周末有人一起打球吗", "楼主的数据来源能贴一下吗", "这个问题我也遇到了", "支持一下，写得很好"]


def write_jsonl(rows):
    fd, path = tempfile.mkstemp(suffix=".jsonl")
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        for r in rows:
            fh.write(json.dumps(r, ensure_ascii=False) + "\n")
    return path


def synthetic_rows(prefix, n=160):
    rows = []
    for i in range(n):
        bad = i % 2 == 0
        base = (BAD if bad else OK)[(i // 2) % 8]
        month, day = 3 + i * 8 // n, 1 + i % 27
        rows.append({"external_id": f"{prefix}-{i}", "reported_at": f"2026-{month:02d}-{day:02d} 10:{i % 60:02d}",
                     "reporter": f"rep{i % 7}", "accused": f"acc{i % 11}", "target_type": "comment",
                     "target_text": f"{base} 第{i}号", "scene": "harassment" if bad and i % 4 == 0 else "spam",
                     "source_label": "violation" if bad else "no_violation"})
    return rows


def label_all(source, disagree_every=0):
    for r in db.q("SELECT id,text FROM ingest_records WHERE status='valid' AND data_source=?", (source,)):
        truth = "violation" if any(b.split(" ")[0][:4] in r["text"] for b in BAD) else "no_violation"
        sample_labels.add(r["id"], truth, "staff:l1")
        second = truth
        if disagree_every and r["id"] % disagree_every == 0:
            second = "no_violation" if truth == "violation" else "violation"
        sample_labels.add(r["id"], second, "staff:l2")
        if second != truth:
            sample_labels.add(r["id"], truth, "staff:arb", arbitration=True)


class Privacy(unittest.TestCase):
    def test_mask_and_pseudonym(self):
        t = privacy.mask("找 zhangsan 电话13912345678，卡 6222 0212 3456 7890 123，ip 10.0.0.1，@lisi 看看", {"zhangsan": "u_x"})
        for raw in ("zhangsan", "13912345678", "6222", "10.0.0.1", "lisi"):
            self.assertNotIn(raw, t)
        self.assertEqual(privacy.residual(t), [])
        self.assertEqual(privacy.residual("手机 13912345678"), ["手机号"])
        a, b = privacy.pseudonym("s1", "bob"), privacy.pseudonym("s1", "bob")
        self.assertEqual(a, b)
        self.assertNotEqual(a, privacy.pseudonym("s2", "bob"))
        self.assertRegex(a, r"^u_[0-9a-f]{12}$")
        self.assertEqual(privacy.pseudonym("s1", ""), "")
        self.assertIn(a, privacy.mask(f"@{a} 你好"))  # 已是假名的提及不再二次替换


class Quality(unittest.TestCase):
    def test_field_leak_needs_support_and_count(self):
        rows = [{"label": "violation", "scene": "a"}] * 12 + [{"label": "no_violation", "scene": "b"}] * 12 +                [{"label": "violation", "scene": "c"}] * 2
        leaks = quality.field_leaks(rows, ["scene"])
        self.assertEqual(sorted(x["value"] for x in leaks), ["a", "b"])  # c 只有 2 条，不报


class Ingest(unittest.TestCase):
    def test_mock_ingest_is_masked_read_only_and_idempotent(self):
        before = counts()
        res = ingest.run(ingest.MockConnector(), "test")
        self.assertEqual((res["fetched"], res["valid"], res["duplicate"], res["rejected"]), (18, 15, 1, 2))
        self.assertEqual(counts(), before, "导入不能写案件、论坛、向量库、处罚或执行表")
        dump = json.dumps(db.q("SELECT * FROM ingest_records") + db.q("SELECT * FROM ingest_rejects"), ensure_ascii=False)
        for raw in RAW_SECRETS:
            self.assertNotIn(raw, dump)
        rec = db.one("SELECT * FROM ingest_records WHERE text LIKE '%幸福小区%'")
        self.assertRegex(rec["text"], r"u_[0-9a-f]{12}")  # 第三方账号名在同批次里出现过 → 换成假名
        dup = db.one("SELECT * FROM ingest_records WHERE status='duplicate'")
        self.assertEqual(db.one("SELECT content_key FROM ingest_records WHERE id=?", (dup["dup_of"],))["content_key"], dup["content_key"])
        reasons = " ".join(r["errors"] for r in db.q("SELECT errors FROM ingest_rejects"))
        self.assertIn("账号类举报", reasons)
        snapshot = db.q("SELECT id,text,status FROM ingest_records ORDER BY id")
        again = ingest.run(ingest.MockConnector(), "test")
        self.assertEqual((again["valid"], again["skipped_existing"]), (0, 16))
        self.assertEqual(db.q("SELECT id,text,status FROM ingest_records ORDER BY id"), snapshot, "重复导入不能覆盖历史记录")

    def test_format_b_and_quarantine(self):
        path = write_jsonl([{"id": "B-1", "scene": "abuse", "label": "violation",
                             "reporter": {"name": "甲用户", "credit": 70}, "reported_user": {"name": "乙用户", "past_violations": 3},
                             "content": [{"author": "甲用户", "time": "2026-05-01 10:00", "type": "post", "text": "原帖"},
                                         {"author": "乙用户", "time": "2026-05-01 10:05", "type": "comment", "text": "甲用户你是猪"}],
                             "edit_history": [{"time": "2026-05-01 10:06", "before": "甲用户你是笨猪", "after": "甲用户你是猪"}]}])
        res = ingest.run(ingest.FileConnector(path, "synthetic", "fmtb"), "test")
        self.assertEqual(res["valid"], 1)
        rec = ingest.record(db.one("SELECT id FROM ingest_records WHERE source='fmtb'")["id"])
        self.assertEqual((rec["scene"], rec["target_type"], rec["source_label"]), ("harassment", "comment", "violation"))
        self.assertNotIn("甲用户", json.dumps(rec, ensure_ascii=False))
        self.assertNotIn("past_violations", json.dumps(rec, ensure_ascii=False))  # 违规史是标签泄露源，不入库
        path2 = write_jsonl([{"external_id": "Q-1", "reported_at": "2026-05-02", "accused": "x1", "target_text": "电话 13700001111"}])
        with patch.object(privacy, "mask", lambda t, names=None: t):
            res = ingest.run(ingest.FileConnector(path2, "synthetic", "quarantine"), "test")
        self.assertEqual(res["quarantined"], 1)
        self.assertIsNone(sample_labels.labelable(db.one("SELECT id FROM ingest_records WHERE source='quarantine'")["id"]))

    def test_file_connector_paths_are_confined(self):
        for bad in ("../secret.key", "..\\x.jsonl", "nope.jsonl", ""):
            with self.assertRaises(ValueError):
                ingest.connector_for("file", bad)
        (ingest.imports_dir() / "ok.jsonl").write_text("", encoding="utf-8")
        self.assertEqual(ingest.connector_for("file", "ok.jsonl", "real").data_source, "real")
        with self.assertRaises(ValueError):
            ingest.FileConnector("x.jsonl", "production")

    def test_http_connector_is_read_only(self):
        with self.assertRaises(ValueError):
            ingest.ReadOnlyHttpConnector()  # 没配置 → 不可用
        with self.assertRaises(ValueError):
            ingest.ReadOnlyHttpConnector("http://forum.example.com", "t")  # 非 https
        calls = []

        def transport(url, hdrs):
            calls.append((url, dict(hdrs)))
            if "cursor=p2" in url:
                return {"items": synthetic_rows("H2", 2), "next_cursor": ""}
            return {"items": synthetic_rows("H1", 3), "next_cursor": "p2"}

        token = "secret-readonly-token-123"
        conn = ingest.ReadOnlyHttpConnector("https://forum.example.com/api", token, transport)
        with self.assertRaises(PermissionError):
            conn.request("POST", "/reports")
        with self.assertRaises(PermissionError):
            conn.request("DELETE", "/reports")
        with self.assertRaises(PermissionError):
            conn.get("/users/ban", {})
        res = ingest.run(conn, "test", 10)
        self.assertEqual((res["fetched"], res["valid"], res["duplicate"], res["data_source"]), (5, 3, 2, "real"))  # 第二页与第一页同文
        self.assertEqual(len(calls), 2)
        self.assertTrue(all(u.startswith("https://forum.example.com/api/reports?") for u, _ in calls))
        self.assertEqual(calls[0][1]["Authorization"], "Bearer " + token)
        everything = json.dumps([db.q(f"SELECT * FROM {t}") for t in ("ingest_batches", "ingest_records", "audit")], ensure_ascii=False)
        self.assertNotIn(token, everything)


class LabelDatasetEval(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        ingest.run(ingest.FileConnector(write_jsonl(synthetic_rows("S")), "synthetic", "syn-forum"), "test")
        ingest.run(ingest.FileConnector(write_jsonl(synthetic_rows("R")), "real", "real-forum-export"), "test")

    def test_1_label_workflow(self):
        rid = db.one("SELECT id FROM ingest_records WHERE source='syn-forum' AND status='valid' ORDER BY id")["id"]
        self.assertNotIn("source_label", sample_labels.labelable(rid))
        self.assertTrue(all("source_label" not in x for x in sample_labels.queue("need_first", 5)))
        self.assertEqual(sample_labels.add(rid, "violation", "staff:a")["status"], "single")
        with self.assertRaises(ValueError):
            sample_labels.add(rid, "violation", "staff:a")  # 同一人不能标两次
        with self.assertRaises(ValueError):
            sample_labels.add(rid, "violation", "staff:x", arbitration=True)  # 没有分歧不能仲裁
        self.assertEqual(sample_labels.add(rid, "no_violation", "staff:b")["status"], "disputed")
        with self.assertRaises(ValueError):
            sample_labels.add(rid, "violation", "staff:c")  # 分歧后不再收初标
        with self.assertRaises(ValueError):
            sample_labels.add(rid, "violation", "staff:a", arbitration=True)  # 初标员不能仲裁
        st = sample_labels.add(rid, "violation", "staff:c", arbitration=True)
        self.assertEqual((st["status"], st["final"]), ("arbitrated", "violation"))
        self.assertTrue(all(r["data_source"] == "synthetic" for r in sample_labels.of_record(rid)))
        dup = db.one("SELECT id FROM ingest_records WHERE status='duplicate'")
        if dup:
            with self.assertRaises(ValueError):
                sample_labels.add(dup["id"], "violation", "staff:a")
        self.assertEqual(db.one("SELECT COUNT(*) n FROM labels")["n"], 0, "样本标注不能混进案件标注表")

    def test_2_datasets_and_evaluation(self):
        db.x("DELETE FROM sample_labels")  # 本测试库内的测试数据
        label_all("synthetic", disagree_every=9)
        label_all("real")
        with self.assertRaises(ValueError):
            datasets.create("bad name!", "real", "t")
        syn = datasets.create("forum-syn", "synthetic", "t")
        real = datasets.create("forum-real", "real", "t")
        self.assertEqual((syn["source"], real["source"]), ("synthetic", "verified_real"))
        self.assertEqual(datasets.create("forum-real", "real", "t")["version"], 2)
        items = datasets.items(real["id"])
        self.assertTrue(all(i["data_source"] == "real" for i in items))
        cutoff = real["params"]["oot_cutoff"]
        groups = {}
        for i in items:
            if i["split"] != "excluded":
                groups.setdefault(i["text_hash"], set()).add(i["split"])
            if i["split"] in ("train", "holdout"):
                self.assertLess(i["reported_at"], cutoff)
            if i["split"] == "oot":
                self.assertGreaterEqual(i["reported_at"], cutoff)
        self.assertTrue(all(len(s) == 1 for s in groups.values()), "同一文本组不能跨划分")
        self.assertEqual(set(real["stats"]["splits"]) - set(datasets.SPLITS), set())

        with self.assertRaises(ValueError):
            evaluation.evaluate(real["id"], "content_lr", "t")  # 草稿不能评测
        f = datasets.freeze(real["id"], "t")
        self.assertRegex(f["sha256"], r"^[0-9a-f]{64}$")
        with self.assertRaises(ValueError):
            datasets.freeze(real["id"], "t")
        self.assertTrue(datasets.verify(real["id"])["ok"])
        out = datasets.export(real["id"], tempfile.mkdtemp())
        self.assertEqual(json.loads(Path(out["dir"], "manifest.json").read_text(encoding="utf-8"))["sha256"], f["sha256"])

        reg_before = json.dumps(ml.registry(), sort_keys=True)
        base = evaluation.evaluate(real["id"], "majority", "t", gates={"min_oot": 10, "min_oot_pos": 3})
        cand = evaluation.evaluate(real["id"], "content_lr", "t", base["id"], gates={"min_oot": 10, "min_oot_pos": 3})
        self.assertEqual(json.dumps(ml.registry(), sort_keys=True), reg_before, "评测不能改模型注册表")
        self.assertGreater(cand["metrics"]["oot"]["n"], 0)
        self.assertIn("not_worse_than_baseline", cand["gates"]["checks"])
        self.assertIsInstance(cand["passed"], bool)
        cmp_ = evaluation.compare(base["id"], cand["id"])
        self.assertEqual(cmp_["dataset_sha256"], f["sha256"])
        block = evaluation.manifest_block(cand["id"])
        self.assertEqual((block["dataset"]["source"], block["evaluation"]["temporal_holdout"]), ("verified_real", True))
        strict = evaluation.evaluate(real["id"], "content_lr", "t")
        self.assertFalse(strict["passed"])
        self.assertFalse(strict["gates"]["checks"]["min_oot"])

        datasets.freeze(syn["id"], "t")
        s_eval = evaluation.evaluate(syn["id"], "content_lr", "t", gates={"min_oot": 1, "min_oot_pos": 1, "min_precision": 0,
                                                                          "min_recall": 0, "max_ece": 1})
        self.assertFalse(s_eval["passed"], "合成数据集评测永远不能通过")
        self.assertFalse(s_eval["gates"]["checks"]["dataset_verified_real"])
        with self.assertRaises(ValueError):
            evaluation.compare(s_eval["id"], cand["id"])  # 不同数据集不能直接对比
        with self.assertRaises(ValueError):
            evaluation.evaluate(real["id"], "content_lr", "t", s_eval["id"])  # 基线必须同一数据集

        # 篡改冻结数据集引用的样本 → 哈希核对失败，拒绝评测和导出
        rid = items[0]["record_id"]
        old = db.one("SELECT text FROM ingest_records WHERE id=?", (rid,))["text"]
        db.x("UPDATE ingest_records SET text=? WHERE id=?", (old + "改", rid))
        self.assertFalse(datasets.verify(real["id"])["ok"])
        with self.assertRaises(ValueError):
            datasets.export(real["id"], tempfile.mkdtemp())
        with self.assertRaises(ValueError):
            evaluation.evaluate(real["id"], "content_lr", "t")
        db.x("UPDATE ingest_records SET text=? WHERE id=?", (old, rid))

        rep = quality.report("real", real["id"])
        self.assertEqual(rep["dataset"]["cross_split_groups"], 0)
        self.assertEqual(rep["dataset"]["late_train"], 0)
        self.assertTrue(rep["dataset"]["hash_ok"])
        self.assertEqual(rep["labels"]["agreement"], 1.0)
        self.assertEqual(rep["labels"]["source_label_agreement"], 1.0)
        syn_rep = quality.report("synthetic", syn["id"])
        self.assertLess(syn_rep["labels"]["agreement"], 1.0)
        self.assertTrue(any("合成数据集" in i["issue"] for i in syn_rep["issues"]))


class Api(unittest.TestCase):
    def setUp(self):
        self.client = TestClient(main.app, base_url="https://testserver")

    def test_permissions_and_flow(self):
        c = self.client
        for role in ("labeler", "reviewer", "rule_manager", "ops", "auditor"):
            self.assertEqual(c.post("/admin/api/data/ingest", headers=headers(role), json={"connector": "mock"}).status_code, 403)
        rows = synthetic_rows("API", 12)
        (ingest.imports_dir() / "api.jsonl").write_text("\n".join(json.dumps(x, ensure_ascii=False) for x in rows), encoding="utf-8")
        r = c.post("/admin/api/data/ingest", headers=headers("model_manager"), json={"connector": "file", "file": "api.jsonl"})
        self.assertEqual((r.status_code, r.json()["valid"], r.json()["data_source"]), (200, 12, "synthetic"))
        self.assertEqual(c.post("/admin/api/data/ingest", headers=headers("admin"),
                                json={"connector": "file", "file": "../secret.key"}).status_code, 400)
        self.assertEqual(c.post("/admin/api/data/ingest", headers=headers("admin"), json={"connector": "http"}).status_code, 400)
        self.assertEqual(c.get("/admin/api/data/records", headers=headers("labeler")).status_code, 403)
        q = c.get("/admin/api/data/label-queue", headers=headers("labeler")).json()["items"]
        self.assertTrue(q and "text" not in q[0])
        rid = q[0]["id"]
        detail = c.get(f"/admin/api/data/records/{rid}", headers=headers("labeler")).json()
        self.assertTrue(detail["can_label"])
        self.assertNotIn("source_label", detail)
        self.assertEqual(c.post(f"/admin/api/data/records/{rid}/labels", headers=headers("labeler"),
                                json={"label": "violation"}).json()["status"], "single")
        self.assertEqual(c.get(f"/admin/api/data/records/{rid}", headers=headers("labeler")).status_code, 404)  # 已投过票
        self.assertEqual(c.post(f"/admin/api/data/records/{rid}/labels", headers=headers("labeler2"),
                                json={"label": "no_violation"}).json()["status"], "disputed")
        self.assertEqual(c.get("/admin/api/data/label-queue?kind=disputed", headers=headers("labeler")).status_code, 403)
        self.assertEqual(c.post(f"/admin/api/data/records/{rid}/arbitrate", headers=headers("labeler"),
                                json={"label": "violation"}).status_code, 403)
        self.assertEqual(c.post(f"/admin/api/data/records/{rid}/arbitrate", headers=headers("reviewer"),
                                json={"label": "violation"}).json()["status"], "arbitrated")
        self.assertTrue(db.one("SELECT 1 FROM audit WHERE actor='staff:reviewer' AND action='仲裁导入样本'"))
        self.assertEqual(c.post("/admin/api/datasets", headers=headers("auditor"), json={"name": "x"}).status_code, 403)
        d = c.post("/admin/api/datasets", headers=headers("model_manager"), json={"name": "api-ds", "data_source": "synthetic"})
        self.assertEqual(d.status_code, 200, d.text)
        did = d.json()["id"]
        self.assertEqual(c.get(f"/admin/api/datasets/{did}", headers=headers("auditor")).status_code, 200)
        self.assertEqual(c.post(f"/admin/api/datasets/{did}/freeze", headers=headers("auditor")).status_code, 403)
        self.assertEqual(c.post(f"/admin/api/datasets/{did}/freeze", headers=headers("model_manager")).status_code, 200)
        self.assertEqual(c.post("/admin/api/evaluations", headers=headers("auditor"), json={"dataset_id": did}).status_code, 403)
        self.assertEqual(c.get("/admin/api/data/quality", headers=headers("model_manager")).status_code, 200)
        self.assertEqual(c.get("/admin/api/data/quality", headers=headers("ops")).status_code, 403)
        cfg = main.rules.load_cfg()
        self.assertFalse(cfg.get("auto_punish_authorized", False))
        self.assertEqual(cfg.get("mode"), "human_confirm_all")


if __name__ == "__main__":
    unittest.main(verbosity=1)
