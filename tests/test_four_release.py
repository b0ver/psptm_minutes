import pytest

from scripts.ops.release_images import SERVICES, Refused, verify_compose, verify_four


def rendered():
    refs = {
        role: f"ghcr.io/test/pkg-{role}@sha256:" + str(i) * 64
        for i, role in enumerate(("runtime", "telemost", "gpu"))
    }
    roles = {**SERVICES, "recap-ingress": "runtime", "recap-gateway": "runtime"}
    slots = ["telemost-agent"] + [f"telemost-agent-{i}" for i in range(2, 5)]
    roles.update(dict.fromkeys(slots, "telemost"))
    services = {
        name: {
            "image": refs[role],
            "pull_policy": "never",
            "labels": {"org.psptm.recorders": "4"},
            "environment": {"MINUTES_RECORDERS": "4"},
        }
        for name, role in roles.items()
    }
    volumes = {}
    for i, name in enumerate(slots, 1):
        key = "recordings" if i == 1 else f"recorder{i}"
        volumes[key] = {"name": "stage_" + key}
        services[name]["environment"] = {
            "MINUTES_SLOT": str(i),
            "MINUTES_OCCUPANCY_OBSERVE": "1",
            "MINUTES_KNOWN_EMPTY_ENABLED": "0",
            "AGENT_DATA_DIR": "/data/telemost",
            "MINUTES_API_URL": "http://api:8080",
        }
        services[name]["volumes"] = [{"source": key, "type": "volume", "target": "/data"}]
    services["db"] = {}
    return {"services": services, "volumes": volumes}, refs


def test_four_requires_separate_release_path():
    config, refs = rendered()
    verify_four(config, refs)
    with pytest.raises(Refused):
        verify_compose(config, refs)


@pytest.mark.parametrize(
    "error", ["volume", "worker", "mode", "slot", "tag", "build", "producer", "bridge", "label"]
)
def test_four_rejects_mixed_or_unsafe_release(error):
    config, refs = rendered()
    services = config["services"]
    agent = services["telemost-agent-3"]
    if error == "volume":
        config["volumes"]["recorder3"]["name"] = "stage_recorder2"
    if error == "worker":
        services["worker"]["scale"] = 2
    if error == "mode":
        agent["environment"]["MINUTES_KNOWN_EMPTY_ENABLED"] = "1"
    if error == "slot":
        agent["environment"]["MINUTES_SLOT"] = "1"
    if error == "tag":
        agent["image"] = "local"
    if error == "build":
        agent["build"] = {"context": "."}
    if error == "producer":
        services["calendar-scheduler"]["environment"]["MINUTES_RECORDERS"] = "1"
    if error == "bridge":
        del services["recap-ingress"]
    if error == "label":
        agent["labels"] = {}
    with pytest.raises(Refused):
        verify_four(config, refs)
