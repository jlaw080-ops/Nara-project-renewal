"""설치계획서에 붙은 파일(설치 도면·장비일람표·지열이용검토서) 저장과 조회."""

import hashlib
import os
import sqlite3
import tempfile
from pathlib import Path
from typing import BinaryIO

from nara.g2b.attach import safe_name

KIND_LABELS = {
    "drawing": "설치 도면",
    "equipment": "장비일람표",
    "geo_review": "지열이용검토서",
    "other": "기타 서류",  # 지열 사업만. 검토서 이름이 다를 때를 대비해 받는다
}
MAX_FILE_BYTES = 200 * 1024 * 1024
_CHUNK = 1024 * 1024


class NrFileError(Exception):
    """저장할 수 없는 파일. 문구를 확장 프로그램에 그대로 돌려준다."""


def save_nr_file(
    conn: sqlite3.Connection,
    root: Path,
    key: str,
    kind: str,
    name: str,
    stream: BinaryIO,
    now: str,
) -> tuple[int, str]:
    """(파일 id, 'created'|'unchanged'). 같은 내용이 다시 오면 새로 두지 않는다.

    내용을 임시 파일에 다 받은 뒤 제자리로 옮긴다 — 끊긴 전송이 반쪽 파일로 남지 않게.
    """
    if kind not in KIND_LABELS:
        raise NrFileError(f"알 수 없는 파일 종류: {kind}")
    plan = conn.execute("SELECT id FROM nr_plan WHERE key = ?", (key,)).fetchone()
    if plan is None:
        raise LookupError(key)
    plan_id = plan["id"]
    folder = Path(root) / "nr" / str(plan_id)
    folder.mkdir(parents=True, exist_ok=True)
    handle, raw_temp = tempfile.mkstemp(dir=folder, prefix=".part-")
    temp = Path(raw_temp)
    try:
        digest, size = hashlib.sha256(), 0
        with os.fdopen(handle, "wb") as out:
            while chunk := stream.read(_CHUNK):
                size += len(chunk)
                if size > MAX_FILE_BYTES:
                    raise NrFileError(f"{MAX_FILE_BYTES // 1024 // 1024}MB를 넘는 파일")
                digest.update(chunk)
                out.write(chunk)
        if not size:
            raise NrFileError("빈 파일")
        sha = digest.hexdigest()
        filename = safe_name(name)
        target = folder / f"{kind}-{sha[:12]}{Path(filename).suffix[:10]}"
        old = conn.execute(
            "SELECT id FROM nr_plan_file WHERE plan_id = ? AND kind = ? AND sha256 = ?",
            (plan_id, kind, sha),
        ).fetchone()
        if old is not None and target.is_file():
            return old["id"], "unchanged"
        temp.replace(target)
        path = target.relative_to(root).as_posix()
        if old is not None:  # 기록은 있는데 파일이 사라졌다 — 다시 채운다
            conn.execute("UPDATE nr_plan_file SET path = ? WHERE id = ?", (path, old["id"]))
            conn.commit()
            return old["id"], "created"
        cursor = conn.execute(
            "INSERT INTO nr_plan_file (plan_id, kind, filename, path, size, sha256, received_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (plan_id, kind, filename, path, size, sha, now),
        )
        conn.commit()
        return cursor.lastrowid, "created"
    finally:
        temp.unlink(missing_ok=True)


def known_keys(conn: sqlite3.Connection, keys: list[str]) -> list[str]:
    """보낸 신청번호 가운데 받아 둔 설치계획서가 있는 것. 확장이 첨부를 받을 대상을 고를 때 쓴다."""
    if not keys:
        return []
    marks = ", ".join("?" * len(keys))
    return [r["key"] for r in conn.execute(f"SELECT key FROM nr_plan WHERE key IN ({marks})", keys)]


def plan_files(conn: sqlite3.Connection, plan_ids: list[int]) -> dict[int, list[sqlite3.Row]]:
    """설치계획서별 파일 목록. 종류 순서는 KIND_LABELS를 따르고, 같은 종류는 새것이 먼저다."""
    found: dict[int, list[sqlite3.Row]] = {i: [] for i in plan_ids}
    if not plan_ids:
        return found
    marks = ", ".join("?" * len(plan_ids))
    rows = conn.execute(
        f"SELECT * FROM nr_plan_file WHERE plan_id IN ({marks}) ORDER BY received_at DESC, id DESC",
        plan_ids,
    ).fetchall()
    order = list(KIND_LABELS)
    for row in sorted(rows, key=lambda r: order.index(r["kind"])):
        found[row["plan_id"]].append(row)
    return found
