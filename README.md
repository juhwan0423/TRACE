# TRACE · Robot Use Agent

[![CPU contracts](https://github.com/juhwan0423/TRACE/actions/workflows/tests.yml/badge.svg)](https://github.com/juhwan0423/TRACE/actions/workflows/tests.yml)
![Python 3.11+](https://img.shields.io/badge/python-3.11%2B-3776ab)
![License MIT](https://img.shields.io/badge/license-MIT-lightgrey)

TRACE turns natural language instructions into actions on a **Unitree Go2**. After each move, **Qwen3-VL 8B** uses a new camera frame and the robot’s measured motion to choose the next action.

## Go2 hardware demo

| [Watch Go2 in the lab · 0:31](https://cdn.jsdelivr.net/gh/juhwan0423/TRACE@051d02ea594941b66d878c2645a98afd8b8e4e34/docs/assets/go2-external.mp4) | [Watch the agent console · 1:22](https://cdn.jsdelivr.net/gh/juhwan0423/TRACE@c8915090005322c138c5b0fc6d40a0261931a4cd/docs/assets/go2-agent-demo.mp4) |
|:---:|:---:|
| [<img src="docs/assets/go2-external.webp" width="460" alt="External camera view of the Go2 walking and turning in the lab">](https://cdn.jsdelivr.net/gh/juhwan0423/TRACE@051d02ea594941b66d878c2645a98afd8b8e4e34/docs/assets/go2-external.mp4) | [<img src="docs/assets/go2-preview.webp" width="460" alt="Onboard RGB feed and agent decisions during the panel search">](https://cdn.jsdelivr.net/gh/juhwan0423/TRACE@c8915090005322c138c5b0fc6d40a0261931a4cd/docs/assets/go2-agent-demo.mp4) |
| External camera · 2× preview · [MP4](https://raw.githubusercontent.com/juhwan0423/TRACE/main/docs/assets/go2-external.mp4) | English captions · 3× preview · [MP4](https://raw.githubusercontent.com/juhwan0423/TRACE/main/docs/assets/go2-agent-demo.mp4) |

The previews are unsynchronized. Click either one for the full video at normal speed.

**Console task** · “Find the electrical panel and get a clear view of it.”

The Go2 stands and takes two short steps. Qwen then reports a clear view and ends the task. The operator then asks it to find another panel. The recording ends while that search is still in progress.

**[At 00:43](https://cdn.jsdelivr.net/gh/juhwan0423/TRACE@c8915090005322c138c5b0fc6d40a0261931a4cd/docs/assets/go2-agent-demo.mp4#t=43)** the console shows why motion feedback matters. Qwen requested a 30° left turn, but the Go2 turned only 19.89° before the time limit. TRACE includes the request, measurement and timeout in the next prompt.

## How the agent works

[![A Jetson on the Go2 supplies frames and state to the TRACE agent. The agent and Qwen run on a DGX Spark.](docs/assets/go2-architecture.svg)](docs/assets/go2-architecture.svg)

- **Observe and decide.** The [agent loop](src/tracebot/providers/go2_agent.py) sends the goal, posture, action history and a RealSense RGB frame to local Ollama. Qwen returns one JSON decision.
- **Check and execute.** TRACE skips frames older than 2 s before inference, requires a standing posture for movement and caps each step at 0.5 m or 45°. The [motion client](src/tracebot/providers/go2_motion.py) waits for the external Jetson ROS 2 bridge to report the result.
- **Inspect and intervene.** The [operator console](scripts/go2_agent_ui.py) pairs each frame with the model reply, HTTP command and measured result. Operators can cancel a run or approve each motion individually (the default). The recording shows automatic execution.

This indoor prototype relies on RGB and model-reported completion. It has no independent collision avoidance or target verification.

## Try the console offline

```bash
git clone https://github.com/juhwan0423/TRACE.git
cd TRACE
python3 scripts/go2_agent_ui.py --demo --fake-vlm
```

Use Python 3.11 or newer. In the Korean UI, select the first example, press **Enter** and approve each action with **실행**. A fixed image, scripted decisions and a mock bridge let you inspect the control flow without a robot or model.

[Hardware setup and operating modes](docs/go2-motion-bridge.md) · [Agent tests](tests/test_go2_agent.py) · [Motion tests](tests/test_go2_motion.py)

## Simulation results

In a separate Spot experiment in Isaac Sim, a person detector reduced posture claims with no worker visible in the cited frame from **8/40 to 1/40**. It also reduced correct, frame-supported answers from **24/40 to 17/40**.

[Simulation demo and setup](docs/simulation.md) · [Paired evaluation](reports/HELDOUT_CONFIRMATION_RESULTS_20261115.md)

## License

[MIT](LICENSE) for the code in this repository. Dependencies, model weights and scene assets keep their own terms. The optional person detector uses Ultralytics YOLO, which is AGPL-3.0.
