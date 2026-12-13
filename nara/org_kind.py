"""수요기관 성격(국가·지자체·교육·공공·기타)을 나눈다. 목록의 '기관 성격' 필터가 쓴다.

나라장터 수요기관 코드(dminsttCd)의 앞자리를 먼저 보고, 코드로 가를 수 없는 기관
(조달청이 따로 매긴 Z 코드, 코드 없이 들어온 기관)은 이름으로 가른다.
- 1·9, ZD: 중앙행정기관·헌법기관과 그 소속, 국방 부대
- 3·4·5: 기초지자체, 6: 광역지자체와 그 사업소
- B·C·D: 공공기관
교육청·대학교는 코드보다 이름이 앞선다 — 시립·도립 대학도 교육기관이다.
"""

import re
import sqlite3

KIND_LABELS = {
    "national": "국가기관",
    "local": "지자체",
    "education": "교육기관",
    "public": "공공기관·지방공기업",
    "other": "기타기관",
}

_EDUCATION = re.compile(r"교육청|교육지원청|대학교(?!병원)|학교$")
_PUBLIC = re.compile(r"공단|공사|진흥원|테크노파크|병원|기술원|KDN|문화재단|^한국")
# 지자체가 세운 재단: '재단법인 남원시…'처럼 법인 이름에 시·군·구가 들어 있다
_LOCAL_FOUNDATION = re.compile(
    r"^(재단법인|\(재\))\s*([가-힣]+(특별시|광역시|도)\s)?[가-힣]{1,3}(시|군|구)"
)
_LOCAL_HEAD = re.compile(
    r"^(서울|부산|대구|인천|광주|대전|울산|세종|경기|강원|충청|충북|충남|"
    r"전라|전북|전남|경상|경북|경남|제주)"
)
_LOCAL_TAIL = re.compile(r"[가-힣](시|군|구)(\s|$|\()")


def classify(name: str, code: str) -> str:
    """기관 이름과 수요기관 코드로 성격 키를 돌려준다. code는 없으면 빈 문자열."""
    if _EDUCATION.search(name):
        return "education"
    if code[:1] in ("1", "9") or code.startswith("ZD"):
        return "national"
    if code[:1] in ("3", "4", "5", "6"):
        return "local"
    if code[:1] in ("B", "C", "D"):
        return "public"
    if _PUBLIC.search(name) or _LOCAL_FOUNDATION.search(name):
        return "public"
    if not code and (_LOCAL_HEAD.search(name) or _LOCAL_TAIL.search(name)):
        return "local"
    return "other"


def refresh_org_kinds(conn: sqlite3.Connection) -> int:
    """모든 기관의 kind를 다시 매긴다. 바뀐 기관 수를 돌려준다. 커밋은 부른 쪽이 한다.

    기관이 늘 때마다가 아니라 통째로 다시 매긴다. 이름만 보고 정한 기관도
    나중에 공고가 들어와 코드가 생기면 코드 기준으로 바뀌어야 한다.
    """
    rows = conn.execute(
        "SELECT o.id, o.name, o.kind, "
        "(SELECT json_extract(n.raw_json, '$.dminsttCd') FROM notice n "
        " WHERE n.org_id = o.id AND n.raw_json IS NOT NULL "
        " ORDER BY n.collected_at DESC LIMIT 1) AS code "
        "FROM org o"
    ).fetchall()
    changed = 0
    for org_id, name, current, code in rows:
        kind = classify(name, code or "")
        if kind != current:
            conn.execute("UPDATE org SET kind = ? WHERE id = ?", (kind, org_id))
            changed += 1
    return changed
