# Go2 agent and motion bridge

The [web console](../scripts/go2_agent_ui.py) runs on the host alongside Ollama. It talks to a separate Jetson service over HTTP. This repository includes the client and a mock server. The robot-side ROS 2 service and model weights are external dependencies.

## Choose a mode

Run commands at the repository root with Python 3.11+. The console binds to loopback and opens a local URL with a session key. Keep that URL private. Use `--no-open` to print the URL without opening a browser.

| Command | Frame and state | Decision | Motion |
|---|---|---|---|
| `python3 scripts/go2_agent_ui.py --demo --fake-vlm` | Static lab image, simulated state | Fixed script | Mock bridge |
| `python3 scripts/go2_agent_ui.py --demo` | Static lab image, simulated state | Local Qwen | Mock bridge |
| `python3 scripts/go2_agent_ui.py --dry-run` | Live bridge, simulated posture changes | Local Qwen | Local stub |
| `python3 scripts/go2_agent_ui.py` | Live bridge | Local Qwen | **Physical robot** |

The model defaults to `qwen3-vl:8b` on Ollama at `http://127.0.0.1:11434/api/chat`. Use `--model` and `--ollama` to override them. The configured endpoint receives camera data. The demo image never changes with motion, so use demo mode to inspect the interface and command flow only.

## Console walkthrough

1. In the scripted demo, select **앞에 있는 배전함에 가서 앉아 봐** (go to the electrical panel and sit). Press Enter to send.
2. Review each frame and the proposed action. **실행** approves a pending action. **거절** declines it and ends the run.
3. Expand the prompt and reply under a step to compare the model output with the bounded command. The timeline stays in memory and retains up to 300 step images.
4. **정지** or Esc cancels the run and requests a stop. In dry-run mode the stop is simulated.

**Physical motion.** The manual pad sends commands directly. Per-step approval covers the agent only. Disabling approval or using `--auto` allows the agent to act without confirmation. A network stop can fail and a command already in progress can continue after disconnect. The RGB agent has no independent obstacle avoidance. Maintain direct supervision and an independent means to stop the robot.

## Client configuration

Set `GO2_MOTION_URL` and `GO2_BRIDGE_TOKEN` in the environment or a private file at `~/.config/tracebot/go2_bridge.env` (override with `GO2_BRIDGE_CONFIG`). Environment values take priority. The default URL is `http://127.0.0.1:8766`. Use a trusted private connection or encrypted tunnel for HTTP traffic. Keep credentials out of the repository.

The bridge must accept `X-Bridge-Token` for all routes except health. The [mock implementation](../src/tracebot/providers/go2_motion_fake.py) documents the expected response shapes.

| Request | Contract |
|---|---|
| GET `/health` | Service availability |
| GET `/state` | Robot state including body height, position and yaw, with age and motion status |
| GET `/frame` | JPEG with numeric `X-Frame-Age-S` header |
| POST `/stand`, `/stand_down`, `/sit`, `/rise_sit` | One posture change and its response codes |
| POST `/move` | One signed axis (`forward_m`, `left_m` or `turn_deg`). The agent waits for completion and reads `ok`, `reason`, `target` and `measured`. |
| POST `/stop` | Request cancellation of active motion |

The agent uses forward motion and turns. The manual pad also supports reversing and lateral motion. Forward steps and rotations are capped in [command_for](../src/tracebot/providers/go2_agent.py). A failed move ends the task and triggers a stop request. The agent accepts a model-reported completion without independent verification.

## Other tools

- [GTK teleoperation](../scripts/go2_teleop_ui.py) requires PyGObject and GTK. Use `python3 scripts/go2_teleop_ui.py --demo` for the mock bridge.
- [Patrol CLI](../scripts/go2_vlm_drive.py) runs a separate movement-only policy. Use `PYTHONPATH=src python3 scripts/go2_vlm_drive.py --dry-run --steps 3` with a live bridge and Ollama. Its optional posture commands can move hardware outside dry-run mode.
- [Read-only monitor](go2-live-monitor.md) displays image descriptions and telemetry.
