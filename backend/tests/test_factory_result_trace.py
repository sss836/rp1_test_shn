import copy
import json
import pytest
from app.core.errors import ApiError
from app.services.factory_result_trace import FIELDS, validate_trace
from test_factory_robot_results import result_row

def fixture():
    row=result_row()
    archive={"sha256":"a"*64,"serial_number":row[2],"rows":[{"record_id":row[0],"values":row}]}
    manifest={"schema":"rp1.summary-trace.v1","csv_sha256":"a"*64,"sample_id":row[2],"formal_statistics_eligible":False,"rows":[dict(dict(zip(FIELDS,row)),row_key="SYS-012",source_token="source-token")],"edit_history":[],"source_history":[],"identity_scope":"local OS only","history_scope":"since upgrade"}
    return manifest,archive

def test_exact_csv_cells_and_formula_escaping():
    manifest,archive=fixture()
    manifest["rows"][0]["actual_result"]="  =formula"
    archive["rows"][0]["values"][13]="'  =formula"
    assert validate_trace(json.dumps(manifest),archive)==manifest

@pytest.mark.parametrize("change", ["sn","hash","record","cell","duplicate","shape","scope"])
def test_invalid_evidence_fails_closed(change):
    manifest,archive=fixture()
    if change=="sn": manifest["sample_id"]="other"
    if change=="hash": manifest["csv_sha256"]="b"*64
    if change=="record": manifest["rows"][0]["record_id"]="other"
    if change=="cell": manifest["rows"][0]["verdict"]="不通过"
    if change=="duplicate": manifest["rows"]*=2
    if change=="shape": manifest["edit_history"]=["spoof"]
    if change=="scope": manifest.pop("identity_scope")
    with pytest.raises(ApiError): validate_trace(json.dumps(manifest),archive)

def test_duplicate_json_keys_rejected():
    _,archive=fixture()
    with pytest.raises(ApiError): validate_trace('{"schema":"x","schema":"y"}',archive)

def test_actual_monitor_export_projects_exactly_to_original_csv(tmp_path):
    from contextlib import closing
    from pathlib import Path
    store_module=pytest.importorskip("rp1_monitor.factory_store")
    from app.services.factory_robot_results import parse_result_csv
    import hashlib
    with closing(store_module.FactoryStore(tmp_path / "local")) as store:
        store.save_estop_pairing("SN-01", "fail")
        store.save_report_edits("SN-01", [], station_id="PC-01")
        path=Path(store.export_result_summary("SN-01", tmp_path / "exports"))
    raw=path.read_bytes()
    parsed=parse_result_csv(raw,"PC-01","simulated")
    archive={**parsed,"sha256":hashlib.sha256(raw).hexdigest()}
    validate_trace(Path(str(path)+".trace.json").read_text(),archive)
