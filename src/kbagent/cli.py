"""命令行入口：kb ingest / search / ask / list / delete / open / mcp / sync / stats / serve / chat / eval / eval-build。"""

from __future__ import annotations

import json
import sys
import time
from pathlib import Path

import typer
from typing import Optional

from .config import Settings
from .errors import KBError, NotFoundError, StudyDisabledError
from .eval.dataset import EvalItem, load_dataset, save_dataset, validate
from .eval.reports import compare_to_markdown, save_json, save_markdown, single_to_markdown
from .eval.runner import Evaluator
from .kb import KnowledgeBase

app = typer.Typer(add_completion=False, help="个人知识库 RAG Agent")
config_app = typer.Typer(help="运行时配置（热切换，无需重启）")
study_app = typer.Typer(help="学习扩展（可选，默认关闭）")
concepts_app = typer.Typer(
    help="概念、出处、消歧与概念页",
    invoke_without_command=True,
)
outline_app = typer.Typer(help="参照系：覆盖率与缺口")
items_app = typer.Typer(
    help="正式题库：列表、出题、标记与隔离",
    invoke_without_command=True,
)
study_app.add_typer(concepts_app, name="concepts")
study_app.add_typer(outline_app, name="outline")
study_app.add_typer(items_app, name="items")
governance_app = typer.Typer(help="治理工具")
sync_app = typer.Typer(help="同步通道预留（默认不上传，不传输内容）")
app.add_typer(config_app, name="config")
app.add_typer(study_app, name="study")
app.add_typer(governance_app, name="governance")
app.add_typer(sync_app, name="sync")


def _kb(settings: Settings | None = None) -> KnowledgeBase:
    return KnowledgeBase(settings)


def _parse_compare(spec: str) -> list[dict]:
    """解析 --compare "rerank=on,off;top_k=3,5" 为参数矩阵。"""
    params: dict[str, list] = {}
    for group in spec.split(";"):
        if not group.strip():
            continue
        key, _, values = group.strip().partition("=")
        key = key.strip()
        if not key or not values:
            raise typer.BadParameter(f"无法解析对比参数: {group}")
        vals: list = []
        for v in values.split(","):
            v = v.strip()
            if v in ("on", "true", "True"):
                vals.append(True)
            elif v in ("off", "false", "False"):
                vals.append(False)
            else:
                try:
                    vals.append(int(v))
                except ValueError:
                    vals.append(v)
        params[key] = vals
    import itertools

    keys = [*params.keys()]  # 注意：不能用内置 list()（被本模块 list 命令遮蔽）
    combos: list[dict] = []
    for values in itertools.product(*[params[k] for k in keys]):
        combos.append(dict(zip(keys, values)))
    return combos


# ================= ingest =================
@app.command()
def ingest(
    path: str = typer.Argument(..., help="文件或目录路径"),
    collection: Optional[str] = typer.Option(None, help="集合名（默认 KB_DEFAULT_COLLECTION）"),
    force: bool = typer.Option(False, help="内容相同也强制重建"),
    no_recursive: bool = typer.Option(False, help="不递归子目录"),
    scope: Optional[str] = typer.Option(None, help="可见范围：default / private / secret"),
):
    """导入文件/目录到知识库（md/txt/pdf，自动去重）。"""
    kb = _kb()
    t0 = time.perf_counter()
    report = kb.ingest(
        path,
        collection=collection,
        force=force,
        recursive=not no_recursive,
        scope=scope,
    )
    _echo_derived(kb)
    cost = time.perf_counter() - t0
    typer.echo(f"新增 {len(report.added)} 篇，跳过 {len(report.skipped)} 篇，失败 {len(report.failed)} 篇（耗时 {cost:.1f}s）")
    for did in report.added:
        typer.echo(f"  + {did}")
    for f in report.failed:
        typer.echo(f"  ! {f['path']}: {f['error']}", err=True)


# ================= search =================
@app.command()
def search(
    query: str = typer.Argument(...),
    top_k: int = typer.Option(None, help="返回条数（默认 KB_TOP_K）"),
    collection: Optional[str] = typer.Option(None),
    no_rerank: bool = typer.Option(False, help="关闭重排"),
    no_rewrite: bool = typer.Option(False, help="关闭查询改写"),
    include_hidden: bool = typer.Option(False, "--include-hidden", help="包含隐藏/私有文档"),
    include_expired: bool = typer.Option(False, "--include-expired", help="包含已过期文档，并标注时间"),
    as_of: Optional[str] = typer.Option(None, help="按 YYYY-MM-DD 判断时效。完整历史查询仍是 P3"),
):
    """语义检索（纯检索，不生成答案）。"""
    kb = _kb()
    hits = kb.search(
        query, top_k=top_k, collection=collection,
        rerank=not no_rerank, rewrite=not no_rewrite,
        include_hidden=include_hidden,
        include_expired=include_expired,
        as_of=as_of,
    )
    if not hits:
        typer.echo("未找到相关内容")
        raise typer.Exit(0)
    for i, h in enumerate(hits, 1):
        media = f"  [图片: {h.media.image_path}]" if h.media else ""
        typer.echo(f"[{i}] 得分 {h.score:.4f} | {h.title} | {h.doc_id}{media}")
        if h.section:
            typer.echo(f"    章节: {h.section}")
        typer.echo(f"    {h.text[:150].replace(chr(10), ' ')}...")
        if h.note:
            typer.echo(f"    {h.note}")


# ================= ask =================
@app.command()
def ask(
    query: str = typer.Argument(...),
    top_k: int = typer.Option(None),
    collection: Optional[str] = typer.Option(None),
    no_rerank: bool = typer.Option(False),
    no_rewrite: bool = typer.Option(False),
    include_hidden: bool = typer.Option(False, "--include-hidden", help="包含隐藏/私有文档"),
    include_expired: bool = typer.Option(False, "--include-expired", help="包含已过期文档，并标注时间"),
    as_of: Optional[str] = typer.Option(None, help="按 YYYY-MM-DD 判断时效。完整历史查询仍是 P3"),
):
    """RAG 问答（带出处引用）。"""
    kb = _kb()
    ans = kb.ask(
        query, top_k=top_k, collection=collection,
        rerank=not no_rerank, rewrite=not no_rewrite,
        include_hidden=include_hidden,
        include_expired=include_expired,
        as_of=as_of,
    )
    typer.echo(ans.text)
    typer.echo("")
    if ans.meta:
        typer.echo(f"# 意图: {ans.meta.get('intent')} | 改写后查询: {ans.meta.get('rewritten_query')}")
    for i, s in enumerate(ans.sources, 1):
        typer.echo(f"[{i}] {s.title} (score={s.score:.3f}) doc_id={s.doc_id}")
        if s.media:
            typer.echo(f"    图片: {s.media.image_path}")
        typer.echo(f"    {s.snippet[:120].replace(chr(10), ' ')}...")


# ================= 管理 =================
@app.command()
def list(
    collection: Optional[str] = typer.Option(None),
    include_hidden: bool = typer.Option(False, "--include-hidden", help="包含隐藏/私有文档"),
):
    """列出知识库文档。"""
    kb = _kb()
    docs = kb.list_documents(collection, include_hidden=include_hidden)
    if not docs:
        typer.echo("知识库为空")
        raise typer.Exit(0)
    width = max(14, *(len(d.doc_id) for d in docs))
    typer.echo(f"{'doc_id':<{width}} {'chunks':>6}  {'media':>5}  title")
    for d in docs:
        typer.echo(
            f"{d.doc_id:<{width}} {d.chunk_count:>6}  {d.media_count:>5}  {d.title}"
        )


@app.command()
def delete(
    doc_id: str = typer.Argument(...),
    collection: Optional[str] = typer.Option(None),
    include_hidden: bool = typer.Option(False, "--include-hidden", help="允许删除隐藏/私有文档"),
):
    """删除文档（级联删除子 chunk 与图片）。"""
    kb = _kb()
    ok = kb.delete_document(doc_id, collection, include_hidden=include_hidden)
    typer.echo(f"已删除 {doc_id}" if ok else f"文档不存在: {doc_id}", err=not ok)
    if not ok:
        raise typer.Exit(1)


@app.command()
def hide(doc_id: str = typer.Argument(...)):
    """隐藏文档（不再出现在检索/列表/问答中）。"""
    kb = _kb()
    ok = kb.hide_document(doc_id)
    typer.echo(f"已隐藏 {doc_id}" if ok else f"文档不存在: {doc_id}", err=not ok)
    if not ok:
        raise typer.Exit(1)


@app.command()
def unhide(doc_id: str = typer.Argument(...)):
    """恢复隐藏文档。"""
    kb = _kb()
    ok = kb.unhide_document(doc_id)
    typer.echo(f"已恢复 {doc_id}" if ok else f"文档不存在: {doc_id}", err=not ok)
    if not ok:
        raise typer.Exit(1)


@app.command()
def events(
    after: int = typer.Option(0, help="只显示 id > after 的事件"),
    limit: int = typer.Option(50),
):
    """查看治理事件（ingest / hide / unhide / delete）。"""
    kb = _kb()
    rows = kb.list_events(after_id=after, limit=limit)
    typer.echo(json.dumps(rows, ensure_ascii=False, indent=2))


@app.command()
def embedding():
    """查看当前激活的 embedding manifest。"""
    kb = _kb()
    typer.echo(json.dumps(kb.get_embedding_manifest(), ensure_ascii=False, indent=2))


@app.command("answer-log")
def answer_log(
    after: int = typer.Option(0, help="只显示 id > after 的记录"),
    limit: int = typer.Option(50),
):
    """查看答案日志。"""
    kb = _kb()
    typer.echo(json.dumps(kb.list_answers(after, limit), ensure_ascii=False, indent=2))


@app.command("audit-log")
def audit_log(
    after: int = typer.Option(0, help="只显示 id > after 的记录"),
    limit: int = typer.Option(50),
):
    """查看审计日志。"""
    kb = _kb()
    typer.echo(json.dumps(kb.list_audit(after, limit), ensure_ascii=False, indent=2))


@governance_app.command("drain")
def governance_drain():
    """消化 doc_events。概念消费者只在 study.enabled 和 study.concepts 都打开时一起跑。"""
    kb = _kb()
    report = kb.drain_consumers()
    typer.echo(json.dumps(report, ensure_ascii=False, indent=2))


@governance_app.command("backfill")
def governance_backfill():
    """为旧文档补充 docs_meta，并把 scope/status 写回已有切块。"""
    kb = _kb()
    created = kb.backfill_governance()
    typer.echo(f"已补充 {created} 条 docs_meta")


@governance_app.command("migrate-parents")
def governance_migrate_parents():
    """迁出已入库父全文。哈希一致才改为回读；不一致标为 diverged。"""
    kb = _kb()
    report = kb.migrate_parent_bodies()
    typer.echo(json.dumps(report, ensure_ascii=False))


relations_app = typer.Typer(help="文档关系。pending 不生效，确认后才生效")
governance_app.add_typer(relations_app, name="relations")


@relations_app.command("list")
def relations_list(
    status: Optional[str] = typer.Option(None, help="pending | confirmed | rejected"),
    rel_type: Optional[str] = typer.Option(None, "--type", help="supersedes | contradicts | related | merged_into"),
    limit: int = typer.Option(50),
):
    """列出文档关系。"""
    kb = _kb()
    rows = kb.list_relations(status=status, rel_type=rel_type, limit=limit)
    typer.echo(json.dumps(rows, ensure_ascii=False, indent=2))


@relations_app.command("confirm")
def relations_confirm(
    src: str = typer.Argument(..., help="关系起点。supersedes 时这是更新的文档"),
    dst: str = typer.Argument(..., help="关系终点。supersedes 时这是被取代的文档"),
    rel_type: str = typer.Argument(..., help="supersedes | merged_into | contradicts | related"),
):
    """确认一条关系。确认前检索结果不变。"""
    kb = _kb()
    try:
        row = kb.confirm_relation(src, dst, rel_type)
    except KBError as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(1) from exc
    typer.echo(json.dumps(row, ensure_ascii=False, indent=2))


@relations_app.command("reject")
def relations_reject(
    src: str = typer.Argument(...),
    dst: str = typer.Argument(...),
    rel_type: str = typer.Argument(...),
):
    """拒绝一条关系。已确认的 supersedes 会收回 superseded 状态。"""
    kb = _kb()
    try:
        row = kb.reject_relation(src, dst, rel_type)
    except KBError as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(1) from exc
    typer.echo(json.dumps(row, ensure_ascii=False, indent=2))


@app.command()
def stats():
    """知识库统计。"""
    kb = _kb()
    s = kb.stats()
    typer.echo(json.dumps(s, ensure_ascii=False, indent=2))


@app.command()
def repair():
    """对账文档库与向量库。

    恢复未写完的替换（旧文档仍可检索）、清理没有父文档的向量，
    并删除已标记待清理的旧文档。可重复执行。
    其他进程若和本库共用 Chroma 目录，会在下次检索时重新打开客户端；
    若那些进程检索仍然为空，需要重启它们。
    """
    kb = _kb()
    report = kb.repair()
    typer.echo(json.dumps(report, ensure_ascii=False, indent=2))
    notice = report.get("notice")
    if isinstance(notice, str) and notice.strip():
        typer.echo(notice, err=True)
    if report.get("errors") or report.get("vectorless"):
        raise typer.Exit(1)


# ================= 运行时开关 =================
@config_app.command("get")
def config_get(name: Optional[str] = typer.Argument(None)):
    """查看运行时开关；不传名称则列出全部。"""
    kb = _kb()
    try:
        if name:
            typer.echo("on" if kb.flag(name) else "off")
            return
    except KBError as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(1) from exc
    for key, enabled in kb.get_flags().items():
        typer.echo(f"{key}={'on' if enabled else 'off'}")


@config_app.command("set")
def config_set(name: str, value: str):
    """开启/关闭运行时开关：on|off。"""
    v = value.strip().lower()
    if v in {"on", "true", "1", "yes", "enable"}:
        enabled = True
    elif v in {"off", "false", "0", "no", "disable"}:
        enabled = False
    else:
        raise typer.BadParameter("value 必须是 on 或 off")
    kb = _kb()
    try:
        now = kb.set_flag(name, enabled)
    except KBError as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(1) from exc
    typer.echo(f"{name}={'on' if now else 'off'}")


@study_app.command("enable")
def study_enable():
    """开启学习扩展（不自动回填历史）。"""
    kb = _kb()
    kb.set_flag("study.enabled", True)
    typer.echo("study.enabled=on")


@study_app.command("disable")
def study_disable():
    """关闭学习扩展（不删除数据）。"""
    kb = _kb()
    kb.set_flag("study.enabled", False)
    typer.echo("study.enabled=off")


def _study_call(kb: KnowledgeBase, fn):
    try:
        return fn()
    except StudyDisabledError as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(2) from exc
    except NotFoundError as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(1) from exc
    except KBError as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(1) from exc


@study_app.command("today")
def study_today(
    as_json: bool = typer.Option(False, "--json", help="JSON 输出，不含答案"),
    minutes: Optional[int] = typer.Option(None, "--minutes", help="时间预算，分钟"),
    vacation: bool = typer.Option(False, "--vacation", help="休假模式，最多 5 道"),
):
    """列出今天的队列。没有正式题时仍是 3 道硬编码题。今天按 Asia/Shanghai。"""
    kb = _kb()
    rows = _study_call(
        kb, lambda: kb.study.today(minutes=minutes, vacation=vacation)
    )
    if as_json:
        typer.echo(json.dumps(rows, ensure_ascii=False, indent=2))
        return
    if not rows:
        typer.echo("今天没有到期的题")
        return
    typer.echo(f"今日到期 {len(rows)} 题")
    for row in rows:
        typer.echo(f"[{row['id']}] {row['stem']}")
        for index, option in enumerate(row.get("options") or []):
            typer.echo(f"    {chr(ord('A') + index)}. {option}")
        typer.echo(f"    来源: {row['source_label']}")
        typer.echo(f"    到期: {row['next_due']}")


@study_app.command("answer")
def study_answer(
    item_id: str = typer.Argument(..., help="题目 id，见 kb study today"),
    response: str = typer.Option(..., "--response", help="作答内容"),
    confidence: Optional[int] = typer.Option(
        None, "--confidence", min=1, max=3, help="信心 1–3，只记在作答上，不参与调度"
    ),
    as_json: bool = typer.Option(False, "--json", help="JSON 输出判分和下次到期"),
):
    """记录一次作答。到期日及之后才改下次到期；提前作答只记账。"""
    kb = _kb()
    result = _study_call(
        kb,
        lambda: kb.study.answer(item_id, response, confidence=confidence),
    )
    if as_json:
        typer.echo(json.dumps(result, ensure_ascii=False, indent=2))
        return
    typer.echo("正确" if result["correct"] >= 1 else "不正确")
    if not result["schedule_updated"]:
        typer.echo(result["schedule_note"])
    typer.echo(
        f"下次到期: {result['next_due']}"
        f"（间隔 {int(result['interval_d'])} 天，ease {result['ease']:.2f}，"
        f"reps {result['reps']}，lapses {result['lapses']}）"
    )
    typer.echo(f"参考答案: {result['expected']}")
    typer.echo(f"出处: {result['source_span']}")
    if result.get("feedback"):
        typer.echo(f"反馈: {result['feedback']}")


def _echo_derived(kb: KnowledgeBase) -> None:
    """命令退出前消化新事件。失败不影响已经完成的入库，也不打印路径。"""
    try:
        report = kb.flush_derived()
    except Exception:
        typer.echo("概念抽取未完成，入库结果保持不变", err=True)
        return
    if report.get("skipped"):
        return
    try:
        count = len(kb.study.list_concepts())
    except Exception:
        typer.echo("概念抽取未完成，入库结果保持不变", err=True)
        return
    typer.echo(f"可见概念 {count} 个")


def _public_drain(report: dict) -> dict:
    if report.get("skipped"):
        return {"skipped": True}
    public = {}
    for name, item in report.items():
        if isinstance(item, dict) and "processed" in item:
            public[name] = {
                "processed": int(item.get("processed") or 0),
                "dead_letter": int(item.get("dead_letter") or 0),
                "cursor": int(item.get("cursor") or 0),
            }
    return public


@concepts_app.callback(invoke_without_command=True)
def concepts_list(
    ctx: typer.Context,
    audit: bool = typer.Option(False, "--audit", help="打印重复率和有意义比例"),
    as_json: bool = typer.Option(False, "--json", help="JSON 输出，不含路径"),
):
    """列出默认可见的概念。隐藏、private、secret、过期和不在允许范围里的不出现。"""
    if ctx.invoked_subcommand is not None:
        return
    kb = _kb()
    payload = _study_call(
        kb,
        lambda: {
            "concepts": kb.study.list_concepts(),
            "audit": kb.study.audit_concepts() if audit else None,
        },
    )
    if as_json:
        typer.echo(json.dumps(payload if audit else payload["concepts"], ensure_ascii=False, indent=2))
        return
    rows = payload["concepts"]
    typer.echo(f"概念 {len(rows)} 个")
    for row in rows:
        typer.echo(f"[{row['id']}] {row['name']}")
        if row.get("definition"):
            typer.echo(f"    定义: {row['definition'][:80]}")
        for mention in row.get("mentions") or []:
            typer.echo(
                f"    出处: 《{mention['title']}》 {mention['doc_id']} {mention['snippet'][:80]}"
            )
    if audit and payload["audit"] is not None:
        _echo_audit(payload["audit"])


def _echo_audit(report: dict) -> None:
    ratio = report.get("meaningful_ratio")
    ratio_text = "无概念" if ratio is None else f"{ratio:.3f}"
    typer.echo(
        f"重复率 {report['duplicate_rate']:.3f}（上限 {report['duplicate_limit']:.2f}）"
    )
    typer.echo(f"有意义 {ratio_text}（下限 {report['meaningful_limit']:.2f}）")
    typer.echo(report["meaningful_rule"])
    typer.echo(
        "人工抽检路径：另取 20 篇真实笔记，看概念能否单独出题。"
        "见 docs/mvp-l1-to-l3.md 的 L2 验收。"
    )
    typer.echo(
        f"建议合并 {report['suggestions']} 条"
        f"（相似度 > {report['merge_similarity']} 只建议，不自动合并）"
    )
    typer.echo(f"抽取 {report['extractor']}（{report['extract_reason']}）")


@concepts_app.command("merge")
def concepts_merge(
    left: str = typer.Argument(..., help="保留的概念 id 或名称"),
    right: str = typer.Argument(..., help="并入左边的概念 id 或名称"),
    dry_run: bool = typer.Option(False, "--dry-run", help="只显示会合并的概念，不写入"),
    as_json: bool = typer.Option(False, "--json"),
):
    """确认一条合并。自动合并只发生在规范化和别名精确命中。"""
    kb = _kb()
    result = _study_call(
        kb, lambda: kb.study.merge_concepts(left, right, dry_run=dry_run)
    )
    if as_json:
        typer.echo(json.dumps(result, ensure_ascii=False, indent=2))
        return
    action = "将合并" if dry_run else "已合并"
    typer.echo(f"{action} {result['drop_name']} → {result['keep_name']}")


@study_app.command("concept")
def study_concept(
    concept_id: str = typer.Argument(..., help="概念 id 或名称"),
    as_json: bool = typer.Option(False, "--json", help="JSON 输出，不含路径"),
):
    """概念页：定义、出处、相关笔记。没有学习记录时掌握度留空。"""
    kb = _kb()
    page = _study_call(kb, lambda: kb.study.concept_page(concept_id))
    if as_json:
        typer.echo(json.dumps(page, ensure_ascii=False, indent=2))
        return
    typer.echo(page["page"])


@study_app.command("drain")
def study_drain():
    """消化概念事件。不回放打开开关之前的历史。"""
    kb = _kb()
    if not kb.flag("study.enabled"):
        typer.echo(
            "学习模块已关闭（study.enabled=off）。摄入、检索和问答不受影响。",
            err=True,
        )
        raise typer.Exit(2)
    report = _study_call(kb, kb.flush_derived)
    typer.echo(json.dumps(_public_drain(report), ensure_ascii=False, indent=2))


@study_app.command("backfill")
def study_backfill(
    dry_run: bool = typer.Option(False, "--dry-run", help="只统计，不抽取"),
    as_json: bool = typer.Option(False, "--json"),
):
    """重放已有文档的概念。打开学习模块不会自动做这件事。"""
    kb = _kb()
    result = _study_call(kb, lambda: kb.backfill_concepts(dry_run=dry_run))
    if not dry_run:
        consumers = result.get("consumers")
        if isinstance(consumers, dict):
            result = dict(result)
            result["consumers"] = _public_drain(consumers)
    if as_json:
        typer.echo(json.dumps(result, ensure_ascii=False, indent=2))
        return
    typer.echo(
        f"文档 {result['documents']} 篇，默认可进入概念的 {result['visible']} 篇"
    )
    typer.echo("未写入" if dry_run else "已重放")


@outline_app.command("import")
def outline_import(
    file: Path = typer.Argument(..., help="参照系 YAML", exists=True, dir_okay=False),
):
    """导入参照系。不修改源笔记。"""
    kb = _kb()
    result = _study_call(kb, lambda: kb.study.import_outline(file))
    typer.echo(f"参照系 {result['domain']}：{result['nodes']} 个节点")


@outline_app.command("coverage")
def outline_coverage(
    domain: Optional[str] = typer.Option(None, "--domain", help="只看一个领域"),
    as_json: bool = typer.Option(False, "--json"),
):
    """对照参照系输出覆盖率与缺口。没有掌握度记录时掌握度覆盖率留空。"""
    kb = _kb()
    report = _study_call(kb, lambda: kb.study.outline_coverage(domain))
    if as_json:
        typer.echo(json.dumps(report, ensure_ascii=False, indent=2))
        return
    coverage = report.get("coverage")
    coverage_text = "无节点" if coverage is None else f"{coverage:.3f}"
    mastery = report.get("mastery_coverage")
    mastery_text = "尚无学习记录" if mastery is None else f"{mastery:.3f}"
    typer.echo(f"领域 {report.get('domain') or '—'}")
    if report.get("source"):
        typer.echo(f"来源 {report['source']}")
    typer.echo(f"节点 {report['nodes']}，有出处 {report['with_mention']}，覆盖率 {coverage_text}")
    typer.echo(f"掌握度覆盖率 {mastery_text}")
    if report["gaps"]:
        typer.echo("缺口:")
        for gap in report["gaps"]:
            typer.echo(f"  - {gap['name']}（{gap['reason']}）")
    else:
        typer.echo("缺口: 无")


@items_app.callback(invoke_without_command=True)
def items_list(
    ctx: typer.Context,
    as_json: bool = typer.Option(False, "--json", help="JSON 输出，不含路径和答案"),
):
    """列出默认可见的正式题。被标记的题不在这里。"""
    if ctx.invoked_subcommand is not None:
        return
    kb = _kb()
    rows = _study_call(kb, lambda: kb.study.list_items())
    public = [
        {
            "id": row["id"],
            "type": row["type"],
            "stem": row["stem"],
            "status": row["status"],
            "source_label": row["source_label"],
            "source_doc_id": row["source_doc_id"],
            "source_chunk_id": row["source_chunk_id"],
            "source_span": row["source_span"],
            "options": row.get("options") or [],
        }
        for row in rows
    ]
    if as_json:
        typer.echo(json.dumps(public, ensure_ascii=False, indent=2))
        return
    typer.echo(f"正式题 {len(public)} 道")
    for row in public:
        typer.echo(f"[{row['id']}] {row['stem']}")
        typer.echo(f"    出处: 《{row['source_label']}》 {row['source_span']}")


@items_app.command("generate")
def items_generate(
    dry_run: bool = typer.Option(False, "--dry-run", help="只统计可见文档，不出题"),
    as_json: bool = typer.Option(False, "--json"),
):
    """按已落地的概念和出处出题。打开开关不会自动做这件事。"""
    kb = _kb()
    result = _study_call(kb, lambda: kb.generate_items(dry_run=dry_run))
    if as_json:
        typer.echo(json.dumps(result, ensure_ascii=False, indent=2))
        return
    typer.echo(
        f"文档 {result['documents']} 篇，默认可出题 {result['visible']} 篇"
    )
    if dry_run:
        typer.echo("未写入")
        return
    typer.echo(f"入库 {result.get('accepted', 0)} 道，丢弃 {result.get('rejected', 0)} 道")


@items_app.command("flag")
def items_flag(
    item_id: str = typer.Argument(..., help="题目 id"),
    as_json: bool = typer.Option(False, "--json"),
):
    """标记一道题。标记后进入隔离区，不再出现在默认列表和今日题目里。"""
    kb = _kb()
    result = _study_call(kb, lambda: kb.study.flag_item(item_id))
    if as_json:
        typer.echo(json.dumps({"id": result["id"], "status": result["status"]}, ensure_ascii=False))
        return
    typer.echo(f"已隔离 {result['id']}")


@items_app.command("review")
def items_review(
    as_json: bool = typer.Option(False, "--json"),
):
    """列出隔离区里的题。"""
    kb = _kb()
    rows = _study_call(kb, lambda: kb.study.list_quarantined_items())
    public = [
        {
            "id": row["id"],
            "type": row["type"],
            "stem": row["stem"],
            "status": row["status"],
            "source_label": row["source_label"],
            "source_span": row["source_span"],
        }
        for row in rows
    ]
    if as_json:
        typer.echo(json.dumps(public, ensure_ascii=False, indent=2))
        return
    typer.echo(f"隔离区 {len(public)} 道")
    for row in public:
        typer.echo(f"[{row['id']}] {row['stem']}")


@study_app.command("stats")
def study_stats(
    as_json: bool = typer.Option(False, "--json"),
):
    """题目统计：曝光数、正确率、被标记率，以及校准误差。"""
    kb = _kb()
    report = _study_call(kb, lambda: kb.study.item_stats())
    if as_json:
        typer.echo(json.dumps(report, ensure_ascii=False, indent=2))
        return
    accuracy = "尚无作答" if report["accuracy"] is None else f"{report['accuracy']:.3f}"
    flag_rate = "无题目" if report["flag_rate"] is None else f"{report['flag_rate']:.3f}"
    calibration = (
        "尚无信心值"
        if report.get("calibration_error") is None
        else f"{report['calibration_error']:.3f}"
    )
    overconfidence = (
        "尚无信心值"
        if report.get("overconfidence") is None
        else f"{report['overconfidence']:.3f}"
    )
    typer.echo(f"题目 {report['items']} 道，曝光 {report['exposures']} 次")
    typer.echo(f"正确率 {accuracy}，被标记率 {flag_rate}")
    typer.echo(f"校准误差 {calibration}，过度自信 {overconfidence}")
    if report.get("paused"):
        typer.echo("被标记率超过 10%，已暂停自动出题")


@app.command("open")
def open_original_cmd(
    doc_id: str = typer.Argument(..., help="文档 id。不接受路径"),
):
    """用 Obsidian 或系统默认应用打开已绑定的原文。

    只打开默认检索也能返回的文档。已过期，或不在默认 scope 允许列表里的文档会失败。
    没有 --include-expired 旁路。只用入库时保存的源路径。
    不读取正文，也不把原文写回应用库。
    """
    from .open_original import open_bound_original

    kb = _kb()
    try:
        result = open_bound_original(kb, doc_id)
    except (NotFoundError, KBError) as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(1) from exc
    via = "Obsidian" if result.opener == "obsidian" else "系统默认应用"
    typer.echo(f"已用{via}打开《{result.title}》（{result.doc_id}）")


@app.command()
def mcp():
    """启动本机 MCP 服务（stdio，不监听端口）。

    工具为 search、ask、open_original。study.enabled 打开后才有 study。
    供本机客户端把 kb-agent 当作知识库组件，例如：kb mcp
    """
    from .mcp.server import serve_stdio

    kb = _kb()
    try:
        serve_stdio(kb)
    finally:
        kb.close()


def _sync_call(fn):
    """同步预留不打开知识库，因此也不加载嵌入模型。"""
    from .sync.service import SyncReservation

    reservation = SyncReservation(Settings().sync_db)
    try:
        return fn(reservation)
    except KBError as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(1) from exc
    finally:
        reservation.close()


@sync_app.command("status")
def sync_status():
    """查看本机同步预留：设备稳定 id 和许可。不打印绝对路径，也不传输。"""
    info = _sync_call(lambda reservation: reservation.describe())
    typer.echo(f"设备 {info['device_id']}")
    typer.echo("传输 开" if info["transport"] else "传输 关")
    typer.echo("移动端 有" if info["mobile_client"] else "移动端 无")
    typer.echo("原件全文 会写入" if info["copies_original"] else "原件全文 不传")
    for name, enabled in info["grants"].items():
        typer.echo(f"{name}={'on' if enabled else 'off'}")
    typer.echo(f"路径映射 {info['mapped']}")


def _grant_key(name: str) -> str:
    from .sync.permissions import normalize_grant_name

    try:
        return normalize_grant_name(name)
    except KBError as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(1) from exc


@sync_app.command("grant")
def sync_grant(
    name: str = typer.Argument(..., help="remote、lan 或 health-remote"),
):
    """打开一项同步许可。remote 与 lan 分开；健康数据进入远程要单独许可。"""
    key = _grant_key(name)
    grants = _sync_call(lambda reservation: reservation.grant(key))
    typer.echo(f"{key}={'on' if grants[key] else 'off'}")


@sync_app.command("revoke")
def sync_revoke(
    name: str = typer.Argument(..., help="remote、lan 或 health-remote"),
):
    """收回一项同步许可。不删除路径映射，也不传输。"""
    key = _grant_key(name)
    grants = _sync_call(lambda reservation: reservation.revoke(key))
    typer.echo(f"{key}={'on' if grants[key] else 'off'}")


@sync_app.command("bind")
def sync_bind(
    path: str = typer.Argument(..., help="本机文件夹。路径只存在这台设备上"),
):
    """把本机文件夹映射到稳定 id。不读取文件，响应里不带绝对路径。"""
    stable_id = _sync_call(lambda reservation: reservation.bind_path(path))
    typer.echo(f"已映射 {stable_id}")


@sync_app.command("rebind")
def sync_rebind(
    stable_id: str = typer.Argument(..., help="文件夹的稳定 id"),
    path: str = typer.Argument(..., help="这台设备上的新文件夹"),
):
    """同一稳定 id 改映射到另一个本机文件夹。"""
    kept = _sync_call(lambda reservation: reservation.rebind_path(stable_id, path))
    typer.echo(f"已映射 {kept}")


@sync_app.command("paths")
def sync_paths():
    """列出已映射的稳定 id。不打印绝对路径。"""
    ids = _sync_call(lambda reservation: reservation.mapped_ids())
    if not ids:
        typer.echo("还没有本机路径映射")
        return
    for stable_id in ids:
        typer.echo(stable_id)


@sync_app.command("id")
def sync_id(
    vault_id: str = typer.Argument(..., help="文件夹的稳定 id"),
    relative: str = typer.Argument(..., help="文件夹内的相对路径"),
    local_doc_id: str = typer.Option(
        "", "--local-doc", help="可选的本机文档 id，不是跨设备主键"
    ),
):
    """给一条记录分配稳定 id。不读取文件，也不传输。"""
    record_id = _sync_call(
        lambda reservation: reservation.register_record(
            vault_id, relative, local_doc_id=local_doc_id
        )
    )
    typer.echo(record_id)


# ================= 服务 =================
@app.command()
def serve(
    host: str = typer.Option(None, help="监听地址。非回环地址必须配置 API Key"),
    port: int = typer.Option(None),
):
    """启动 REST API 服务（uvicorn）。

    未配置 API Key 时只能监听本机回环地址，并打印警告。
    绑定 0.0.0.0 等非回环地址且没有 Key 时拒绝启动。
    """
    import uvicorn

    from .api.server import (
        OPEN_AUTH_WARNING,
        api_auth_disabled,
        create_app,
        ensure_api_bind_allowed,
    )
    from .errors import ConfigError

    settings = Settings()
    host = host or settings.api_host
    port = port or settings.api_port
    try:
        ensure_api_bind_allowed(settings, host)
    except ConfigError as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(1) from exc
    if api_auth_disabled(settings):
        typer.echo(OPEN_AUTH_WARNING.format(host=host), err=True)
    # CLI 已经打印过警告，避免日志再打一遍。
    app_ = create_app(settings=settings, bind_host=host, warn_open_auth=False)
    typer.echo(f"REST API: http://{host}:{port}  (docs: /docs)")
    uvicorn.run(app_, host=host, port=port)


@app.command()
def chat():
    """启动 Gradio 聊天界面。"""
    from .ui.chat import build_demo

    kb = _kb()
    demo = build_demo(kb)
    demo.launch(server_name="127.0.0.1", server_port=Settings().ui_port)


# ================= 评估 =================
@app.command()
def eval(
    dataset: str = typer.Option("eval/datasets/baseline.jsonl", help="评测集路径"),
    mode: str = typer.Option(
        "full",
        help="retrieval | full | refusal | near_miss | conflict | expiry",
    ),
    top_k: int = typer.Option(None),
    collection: Optional[str] = typer.Option(None),
    no_rerank: bool = typer.Option(False),
    no_rewrite: bool = typer.Option(False),
    compare: Optional[str] = typer.Option(None, help="对比实验，如: rerank=on,off;top_k=3,5"),
    output: Optional[str] = typer.Option(None, help="报告输出路径（目录）"),
):
    """运行评估。

    ``refusal`` 计算库外 ``refusal_recall``，不调用裁判。
    ``near_miss`` / ``conflict`` / ``expiry`` 使用数据集里自带的笔记，跑完会删掉这些临时文档。
    没有 LLM key 时，部分覆盖识别率记为跳过；冲突呈现和过期排除仍然计算。
    """
    if mode not in {"retrieval", "full", "refusal", "near_miss", "conflict", "expiry"}:
        typer.echo(
            "mode 只能是 retrieval、full、refusal、near_miss、conflict 或 expiry",
            err=True,
        )
        raise typer.Exit(1)
    kb = _kb()
    items = load_dataset(dataset)
    if not items:
        typer.echo(f"评测集为空: {dataset}", err=True)
        raise typer.Exit(1)
    problems = validate(items, {d.doc_id for d in kb.list_documents()})
    if problems:
        typer.echo("评测集校验问题：", err=True)
        for p in problems[:20]:
            typer.echo(f"  - {p}", err=True)
        if len(problems) > 20:
            typer.echo(f"  ... 共 {len(problems)} 条", err=True)
        raise typer.Exit(1)

    evaluator = Evaluator(kb, kb.settings)
    out_dir = Path(output) if output else Path("eval/reports")
    out_dir.mkdir(parents=True, exist_ok=True)

    if compare:
        param_sets = _parse_compare(compare)
        results = evaluator.compare(
            items, mode=mode, param_sets=param_sets, collection=collection
        )
    else:
        results = [
            evaluator.run(
                items, mode=mode, top_k=top_k,
                rerank=not no_rerank, rewrite=not no_rewrite,
                collection=collection,
            )
        ]
    md = compare_to_markdown(results)
    typer.echo(md)
    stamp = time.strftime("%Y%m%d_%H%M%S")
    save_markdown(results, out_dir / f"report_{stamp}.md")
    for r in results:
        tag = "_".join(f"{k}{v}" for k, v in r.config.items() if k in ("top_k", "rerank", "rewrite"))
        save_json(r, out_dir / f"report_{stamp}_{tag}.json")
    typer.echo(f"\n报告已保存到 {out_dir}/")


@app.command(name="eval-build")
def eval_build(
    source_dir: str = typer.Argument(..., help="从中抽样的文档目录"),
    output: str = typer.Option("eval/datasets/baseline.jsonl", help="评测集输出路径"),
    samples: int = typer.Option(8, help="生成问答对数"),
    collection: Optional[str] = typer.Option(None),
):
    """LLM 辅助生成基线评测集（需人工抽检修正后使用）。"""
    kb = _kb()
    docs = kb.list_documents(collection)
    if not docs:
        typer.echo("知识库为空，请先 ingest", err=True)
        raise typer.Exit(1)
    sampled = docs[: samples * 3] if len(docs) > samples else docs
    items: list[EvalItem] = []
    for d in sampled[:samples]:
        prompt = (
            "基于下面这篇文档，生成 1 个知识问答评测对。\n"
            "要求：问题有明确答案、可检索验证；JSON 输出。\n"
            f"文档标题：{d.title}\n文档内容（截断）：\n{_parent_excerpt(d, 1500)}\n"
            "只输出 JSON：{\"query\": \"问题\", \"expected_answer\": \"参考答案\", \"category\": \"事实问答|概念解释|操作步骤|对比分析|综合\"}"
        )
        try:
            res = kb._llm.chat_json([{"role": "user", "content": prompt}])
            items.append(
                EvalItem(
                    query=res.get("query", ""),
                    expected_answer=res.get("expected_answer", ""),
                    relevant_doc_ids=[d.doc_id],
                    category=res.get("category", ""),
                )
            )
        except Exception as exc:
            typer.echo(f"跳过 {d.doc_id}: {exc}", err=True)
    save_dataset(items, output)
    typer.echo(f"已生成 {len(items)} 条评测对 → {output}")
    typer.echo("⚠️ 请人工抽检/修正后使用；relevant_doc_ids 已自动标注来源文档。")


def _parent_excerpt(doc, limit: int) -> str:
    """评测抽样用的正文窗口。绑定文档只在哈希一致时回读源文件。"""
    from .errors import IngestError
    from .ingestion.source_text import read_verified_source
    from .models import SOURCE_BOUND
    from .retrieval.source_window import slice_parent_window

    if doc.source_kind == SOURCE_BOUND and doc.source_path:
        try:
            cleaned = read_verified_source(doc.source_path, doc.content_hash or "")
        except (OSError, IngestError):
            cleaned = None
        if cleaned is None:
            return doc.summary
        return slice_parent_window(cleaned, start=0, end=limit, max_chars=limit)
    if doc.full_text:
        return doc.full_text[:limit]
    return doc.summary


def main() -> None:
    app()


if __name__ == "__main__":
    main()
