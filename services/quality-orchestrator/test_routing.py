"""Unit test for the S3 canary routing decision (no network).

main.py needs ddtrace and FastAPI, so run it in the built image:
  docker run --rm -e DD_TRACE_ENABLED=false -v "$PWD/services/quality-orchestrator/test_routing.py:/test/test_routing.py:ro" \
    registry.home.kamau.cloud/comfuel/quality-orchestrator:1.0.2 python /test/test_routing.py
It also runs under pytest where those packages are installed.
"""
import main
from main import TankRequest, vision_route


def tank(plant: str, line: str) -> TankRequest:
    return TankRequest(tank_id="TK-1", serial_number="CF-1", barcode_serial="CF-1", plant=plant, line=line,
                       oem="oem-b", part_number="PN-B-2040")


def test_canary_only_when_s3_on_and_line_matches():
    assert vision_route("toledo", "line-2", True) == "canary"
    assert vision_route("toledo", "line-2", False) == "stable"
    for plant, line in (("toledo", "line-1"), ("kalamazoo", "line-2"), ("fort-wayne", "line-2")):
        assert vision_route(plant, line, True) == "stable"
        assert vision_route(plant, line, False) == "stable"


def test_url_and_span_tag_follow_the_route():
    on = set()
    main.chaos.enabled = lambda sid: sid in on
    with main.tracer.trace("vision.checks") as span:
        assert main._vision_url(tank("toledo", "line-2")) == main.VISION_URL
        assert span.get_tag("vision.route") == "stable"
        on.add("S3")
        assert main._vision_url(tank("toledo", "line-2")) == main.VISION_CANARY_URL
        assert span.get_tag("vision.route") == "canary"
        assert main._vision_url(tank("toledo", "line-1")) == main.VISION_URL
    assert main.VISION_CANARY_URL == "http://vision-gateway-canary:8080"
    assert (main.CANARY_PLANT, main.CANARY_LINE) == ("toledo", "line-2")


if __name__ == "__main__":
    for name, fn in list(globals().items()):
        if name.startswith("test_"):
            fn()
            print(f"PASS {name}")
