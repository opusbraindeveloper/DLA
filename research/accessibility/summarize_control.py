#!/usr/bin/python3
"""Derive comparative counters from retained evidence, without rerunning UI."""
import hashlib
import json
from pathlib import Path

HERE=Path(__file__).resolve().parent
cases=[]
for prefix in ("control-","control-before-","control-after-","control-full-","control-late-clean-","control-early-clean-","control-title-focus-","control-title-product-"):
    path=HERE/(prefix+"orca-result.json")
    result=json.loads(path.read_text())
    minimal=[step for step in result["steps"] if step["step"].startswith("minimal-tab")]
    dla=[step for step in result["steps"] if step["step"].startswith("dla-tab")]
    def control_speech(steps,expected):
        return [utterance for step in steps for utterance in step["utterances"]
                if any(name in utterance["text"] for name in expected)]
    cases.append({"artifact":path.name,"sha256":hashlib.sha256(path.read_bytes()).hexdigest(),
        "passed":result["passed"],"listeners_before_webview_creation":result.get("listeners_registered_before_webviews"),
        "variant_mode":result.get("variant_mode"),"served_product_asset_hashes_match":result.get("served_product_asset_hashes_match"),
        "web_tree_traversed_before_registration":result.get("web_tree_traversed_before_registration"),
        "normal_nested_watcher":result.get("normal_nested_keyboard_watcher_active",False),
        "dom_steps_announced":sum(bool(step["utterances"]) for step in result.get("dom_steps",[])),
        "dom_focused_notifications":sum(event["step"].startswith("dom-") and "focused" in event["type"] for event in result["events"]),
        "dom_queue_sizes":[step["orca_queue_size"] for step in result.get("dom_steps",[])],
        "trusted_minimal_keydowns":max((sum(event["type"]=="keydown" and event["trusted"] for event in step["state"]["events"]) for step in minimal),default=0),
        "trusted_dla_keydowns":max((sum(event["type"]=="keydown" and event["trusted"] for event in step["state"]["events"]) for step in dla),default=0),
        "minimal_control_speech":control_speech(minimal,("First control","Second control","Third control")),
        "dla_control_speech":control_speech(dla,("Saltar al contenido","DLA · DownLoadAnything","Descubrir","Descargas","Biblioteca","Historial")),
        "flow_checks":result.get("flow_checks"),"cleanup":result.get("fixture_cleanup"),
        "nested_server_stopped":result.get("nested_server_stopped"),"nested_socket_removed":result.get("nested_socket_removed"),
        "private_runtime_removed":result.get("private_runtime_removed")})
output={"derived_only":True,"runtime_rerun":False,"cases":cases,
    "limits":["No universal late-launch or framework conclusion","Historical pre-fix expanded cases remain false; title-focus clone and integrated actual product pass their keyboard flow",
              "Original control-*/before/after/full results include a historical minimal_dom_keydowns counter bug; trusted counters here derive directly from retained DOM records",
              "Speech output is captured from genuine Orca with audio driver disabled; it was not heard through a synthesizer"]}
(HERE/"control-diagnosis.json").write_text(json.dumps(output,ensure_ascii=False,indent=2)+"\n")
print(json.dumps({"cases":len(cases),"summary":"control-diagnosis.json","runtime_rerun":False}))
