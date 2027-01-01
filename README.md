<p align="center"><img src="docs/banner.svg" alt="model-debugger: breakpoints for a language model that is already running" width="100%"></p>

<p align="center">
<img alt="status: experimental" src="https://img.shields.io/badge/status-experimental-ffa64d">
<img alt="platform: Linux and Windows" src="https://img.shields.io/badge/platform-Linux%20%7C%20Windows-3a7bd5">
<img alt="engine: Gufo 0.42" src="https://img.shields.io/badge/engine-Gufo%200.42-5fd0ff">
<img alt="model: Qwen4-35B-A3B" src="https://img.shields.io/badge/model-Qwen4--35B--A3B-5fe08a">
<img alt="python 3" src="https://img.shields.io/badge/python-3-8fa3cf">
<a href="https://www.paypal.com/donate?hosted_button_id=W2V4UD4SEXW6J"><img alt="donate with PayPal" src="https://img.shields.io/badge/donate-PayPal-0070ba?logo=paypal&logoColor=white"></a>
<a href="https://discord.gg/Xqzf6Md7jb"><img alt="chat on Discord" src="https://img.shields.io/badge/chat-Discord-5865f2?logo=discord&logoColor=white"></a>
</p>

**model-debugger** puts breakpoints on a language model. It attaches from outside to an engine that is already running, stops the answer after any layer, in the middle of a word, and lets you read the state, change it, step one layer and go on from the same point.

As far as we know, this is the first debugger for language models that works from the outside, like gdb: it attaches to an engine that is already running, stops a forward pass at a layer, lets you read and change the state, steps one layer and resumes. We looked at 16 debuggers and similar tools and found none that does all four.

<p align="center"><img src="docs/page.jpg" alt="The page: the list of layers stopped at layer 13, the two answers, the state at that layer, what was proven and the log" width="100%"></p>
<p align="center"><sub>Stopped at layer 13, after word 11. Left: the layers and how much each one moved the state. Centre: both answers and the state you can edit. Right: what this session proved. This picture uses the fake engine that comes with the project, so the words mean nothing.</sub></p>

[What you can do](#what-you-can-do) · [Try it without a GPU](#try-it-without-a-gpu) · [Use it on a model](#use-it-on-a-model) · [From Python](#from-python) · [How it works](#how-it-works) · [What was tested](#what-was-tested) · [Limits](#limits) · [Credits](#credits)

<a id="about-the-method"></a>

## About the method: exploratory experimentation

The studies and tests in this repository are done by *exploratory experimentation*: they start from an initial concept, not from ready-made theory, and follow what the experiments show. You cannot reach a completely new place with a manual that already tells you what the road is like and how it works.

So you will find fanciful names and analogies inside scientific parts, sometimes for things that already have a technical name. The name shows how the idea was explored. What supports each result is the measurements, controls and limits written next to it.

## What you can do

- **Stop** after any layer. The later layers have not run yet.
- **Read and change** the state at that layer: multiply it, change single values, copy it to another stop, undo.
- **Step** one layer, or **continue** to the next stop. The held pass goes on; it is not run again.
- **Pause** an answer that is already running.
- **Compare:** the same question also runs without stopping. If you change nothing, both answers must be the same.
- **Check the claims:** each mark under "Proven in this session" needs an event from the engine or a number read back, never a click. The log keeps every event with its time and can be downloaded.

## Try it without a GPU

You need Python 3.9 or newer and numpy. The project brings a fake engine with the same files and routes as the real one:

```
git clone https://github.com/Aero-by-AI/model-debugger
cd model-debugger
pip install -r requirements.txt
python engine/fake_engine.py serve --port 8193 --control control --layers 40
```

In another terminal:

```
python server.py --control control --url http://127.0.0.1:8193
```

Open http://127.0.0.1:8767, click a layer, write a question and press **Run**. The words are nonsense, but stopping, editing and going on work as on a real model.

## Use it on a model

The stop happens inside the engine, so the engine needs a patch. Today that means Linux, an AMD GPU with ROCm, [Gufo](https://github.com/gufo-org/gufo) 0.42.0 and Qwen4-35B-A3B.

1. Build Gufo with [`engine/gufo-debugger.patch`](engine/gufo-debugger.patch). [`engine/README.md`](engine/README.md) has the commands, also for a container.
2. Start it without MTP and with a control directory:

   ```sh
   mkdir -p control
   GUFO_TAP_DIR=$PWD/control GUFO serve --port 8091 llm --model MODEL.gguf
   ```

3. Start the page, as the same user as the engine:

   ```sh
   python3 server.py
   ```

It finds the engine by itself, through its process. If it does not, give `--control` and `--url` as above.

> [!WARNING]
> While breakpoints are armed, **every** request on that engine stops, also the ones from other programs. Use an engine that nobody else is using.

The page only answers on the computer where it runs. From another one, use an SSH tunnel: `ssh -L 8767:127.0.0.1:8767 HOST`.

## From Python

`model_debugger.py` works without the page:

```python
import model_debugger

d = model_debugger.Debugger()          # or Debugger(control='control', url='http://127.0.0.1:8193')
d.run('What is the capital of France?', [20])

d.wait()                               # stopped after layer 20
state = d.state()                      # numpy array, streams x numbers
d.scale(0.5)                           # also set_value, set_state, copy, paste, undo
d.step()                               # one more layer
print(d.wait()['layer'])               # 21

d.set_breakpoints([])
d.resume()
d.wait()                               # None: the answer is over
print(d.base, d.text, sep='\n')        # without stopping, with the change
```

## How it works

- **The patch** makes the engine hold the pass after a layer, write the state to a file and wait for a command. Without `GUFO_TAP_DIR` the engine behaves as before.
- **The two talk through small files** in the control directory: the engine writes `event`, `events.log` and `stop.bin`; the debugger writes `control` and `command`. [`engine/PROTOCOL.md`](engine/PROTOCOL.md) describes them, so you can write another client, or teach another engine to stop.
- **Nobody stays stuck.** Without a command the engine releases itself after 60 seconds. The open page renews that time.
- **If the debugger goes down** in the middle of a stop, start it again: it picks up the log, the changes and the undo from there. The text of that answer is lost.

## What was tested

| What | Where | Result |
| --- | --- | --- |
| The patch: stop and go on without changing anything | real engine, Qwen4-35B-A3B cut down to 4 layers | bit-identical answer |
| The patch: an edit while stopped against the same edit without stopping | same | 12 of 12 bit-identical |
| The protocol (`engine/breakpoint_test.py`) | fake engine | 17 of 17 |
| The debugger and its page (`test_model_debugger.py`) | fake engine, Windows 11, Python 3.14 | 13 of 13 |

Not tested yet: the full 40-layer model, this debugger against the real engine, and its automatic search for the engine on a real Linux machine (the test uses a made-up `/proc`). It was separated from the Debugger tab of live-weights; an earlier version of that tab passed 26 of 26 checks on the real engine with the cut-down model. [`engine/README.md`](engine/README.md#what-we-tested) has every result.

## Limits

- **One engine and one model:** Gufo 0.42.0 on ROCm with Qwen4-35B-A3B. Another engine needs its own version of the patch.
- **No MTP drafting,** and one conversation at a time.
- **Slower with breakpoints armed:** those passes run without a recorded graph.
- **The state is what goes through the layer,** four streams of 2,048 numbers. The difference between two layers includes what the streams carry along, not only what the layer wrote.
- **Answers go up to 200 tokens,** with thinking off. `--max-tokens` changes the length.

<details>
<summary><b>Run the tests</b></summary>

```
python test_model_debugger.py
```

Starts the fake engine and checks stopping, stepping, editing, undoing, pausing, the comeback after a crash and the server.
</details>

## Credits

### Made by Josué Iñaki Pico (Aero-by-AI)

**model-debugger** is created and maintained by [Josué Iñaki Pico (Aero-by-AI)](https://github.com/Aero-by-AI). These parts are our own work:

| Tool | What it does |
| --- | --- |
| Layer breakpoints | The patch that holds a pass after a layer and goes on from the same point. |
| Protocol | The files the engine and the debugger exchange. |
| Debugger | Questions, breakpoints, edits, undo, comparison and the comeback after a crash. |
| Proven in this session | Marks that only an event of the engine or a number read back can turn on. |
| Fake engine | The same files and routes without a GPU, for trying and for tests. |

### The idea behind these tools

Editing the weights of a model in real time, directly in GPU memory while it runs, is the idea by Josué Iñaki Pico (Aero-by-AI) that started all of this. It became [live-weights](https://github.com/Aero-by-AI/live-weights). The breakpoints here were born in its Debugger tab. Other ideas of ours in that project, with the name each one has there:

- **Partial load:** send layers from VRAM to RAM and back while the model stays loaded, or start the engine from a skeleton, a copy of the model that is almost empty, and pull in only the weights you want.
- **Agent sandbox:** a closed place where the model studies and edits its own weights.
- **Validation:** plain code, not an AI, decides whether an edit made the model better.
- **Pulse:** fix a wrong answer with the smallest change it can find, starting where touching the model helps most.
- **Steering directions:** find the direction of a behavior and turn it on or off.
- **Targeted answer edit:** change one answer and measure how far the change spreads.
- **Persistent edits:** put the chosen edits back when the model reloads.
- **Expert pruning:** cut pieces of the model for as long as harder and harder sums stay exact.
- **Tensor names:** the model names its own parts, from what breaks when each one is zeroed.
- **State map:** every test adds to a map of the model, like charting a brain.
- **Activation trace:** follow each word through the layers and see which parts of the model a question used.

In progress, not published yet:

- **A language for weights:** a programming language that compiles straight into weight edits, applied while the model is loaded.
- **Layer rotation:** turn a whole layer to shorten the way to the answer. An experiment: so far it has not improved the model.
- **Live region search:** run [Heretic](https://github.com/p-e-w/heretic) (by p-e-w, AGPL-3.0) on a model that is already loaded, to find regions such as emotions. Running it live is our idea; Heretic is not ours.

### From others

| Here | From | License |
| --- | --- | --- |
| The engine the patch changes | [Gufo](https://github.com/gufo-org/gufo) | MIT |
| The model it was made for | [Qwen4-35B-A3B](https://huggingface.co/Qwen/Qwen4-35B-A3B) by Qwen | Apache-2.0 |
| Breakpoint, step, continue, attach | the vocabulary of classic debuggers such as gdb | |

## Other tools by Josué Iñaki Pico (Aero-by-AI)

- [live-weights](https://github.com/Aero-by-AI/live-weights): edit the weights of a model while it is running.
- [model-inspection](https://github.com/Aero-by-AI/model-inspection): read everything a GGUF file says about a model, and compare two files.
- [weight-shapes](https://github.com/Aero-by-AI/weight-shapes): see the weights of a model as shapes.
- [moe-scanner](https://github.com/Aero-by-AI/moe-scanner): look inside every expert of a GGUF model without loading it.
- [weight-edits](https://github.com/Aero-by-AI/weight-edits): the editing methods as a small numpy library.
- [partial-load](https://github.com/Aero-by-AI/partial-load): decide how much of a model is really loaded, while it runs.
- [eval-mutation](https://github.com/Aero-by-AI/eval-mutation): test your tests by damaging the model on purpose.
- [gguf-diff](https://github.com/Aero-by-AI/gguf-diff): what changed between two GGUF files, tensor by tensor.
- [Learn AI](https://github.com/Aero-by-AI/Didactic-AI-Tools-Learn-AI): learn how a model works inside, with interactive 3D pages.
- [layer-twins](https://github.com/Aero-by-AI/layer-twins): which experts of one layer match the experts of another, from the model file alone.
- [trail-map](https://github.com/Aero-by-AI/trail-map): how long each SSM head of a model tends to remember, from the model file alone.
- [part-cards](https://github.com/Aero-by-AI/part-cards): what each type of tensor reads, writes and computes, with the line of engine code that shows it.
- [weight-editor](https://github.com/Aero-by-AI/weight-editor): read and edit the weights of a language model while it runs.
- [agent-sandbox](https://github.com/Aero-by-AI/agent-sandbox): let the model work on its own weights inside a closed box, and undo everything at the end.

## Updates

- **27 Dec 2026:** License changed to MIT.
- **26 Dec 2026:** First public version.

## Community

Questions, results and ideas are welcome on the [Live weights Discord](https://discord.gg/Xqzf6Md7jb).

## Support this project

Help me improve my lab, my experiments and these tools. Every donation goes to equipment, RAM and the electricity bill.

[![Donate with PayPal](https://img.shields.io/badge/Donate-PayPal-0070ba?style=for-the-badge&logo=paypal&logoColor=white)](https://www.paypal.com/donate?hosted_button_id=W2V4UD4SEXW6J)

**Bitcoin (BTC), Bitcoin network only:**

```
16RsnRRLSuAVhqcXRdu5DExvowZJoKYmBg
```

Send more than 0.000005 BTC: smaller amounts may not be credited.

**USDT, BNB Smart Chain (BEP20) only:**

```
0x4b8c1866b75fa5ce2c740e8a3137169c208a47a1
```

Send more than 0.01 USDT: smaller amounts may not be credited.

**USDT, Tron (TRC20) only:**

```
TPh1GhLk9bC9vWNHUDiBszjtZwGUcE8ZvG
```

Send more than 0.01 USDT: smaller amounts may not be credited.

## License

[MIT](LICENSE). Copyright (C) 2026 Josué Iñaki Pico (Aero-by-AI). The patch for Gufo is MIT too, with its own copyright: see [NOTICE](NOTICE).
