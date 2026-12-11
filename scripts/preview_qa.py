"""실지갑 QA 파일(data/qa/W??.json, git 제외)을 네트워크 없이 결과 화면에 띄운다. 화면 확인용.

실행: streamlit run scripts/preview_qa.py --server.port 8503  →  http://localhost:8503/?w=W03
      새로 받은 묶음은 ?set=day14&w=W05 (data/qa/day14/W05.json), 버전별 묶음은 ?set=v023&w=W04
      90일·전체로 받은 묶음은 &part=recent를 붙이면 같은 조회의 최근 30일 부분만 30일 화면으로 띄운다
      (사람 검토 3-10·3-11: 같은 순간의 30일 화면과 판정을 나란히 보려고, v0.3.2)
주소 입력칸을 쓰지 않으므로 대화·로그에 지갑 주소를 적을 일이 없다(화면에는 줄인 주소만 나온다).
"""

import json
import re
import runpy
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import streamlit as st  # noqa: E402

from src.hyperliquid.collector import snapshot_from_dict  # noqa: E402


sample, folder = st.query_params.get("w", "W01"), st.query_params.get("set", "")
part = st.query_params.get("part", "")
path = ROOT / "data" / "qa" / folder / f"{sample}.json"
key = f"{folder}/{sample}/{part}"
if re.fullmatch(r"W\d{2}", sample) and re.fullmatch(r"(day\d+|v\d+)?", folder) and part in ("", "recent") \
        and path.exists() and st.session_state.get("_qa_sample") != key:
    raw = json.loads(path.read_text())
    if part == "recent":
        raw = raw.get("recent")  # 30일 묶음에는 없다 → 결과 없이 첫 화면
    st.session_state.pop("snapshot", None)
    if raw:
        st.session_state["snapshot"] = snapshot_from_dict(raw)
    st.session_state["_qa_sample"] = key

runpy.run_path(str(ROOT / "app.py"), run_name="__main__")
