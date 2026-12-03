"""Export the SpeechBrain ECAPA speaker model to the ONNX graph speaker ID loads.

Provisioning only — not run by the app or CI. Needs torch, speechbrain and
onnxruntime (the WSL wake-training venv has all three; see
``docs/speaker-id-prototype.md``). Download the checkpoint first, e.g.
``huggingface_hub.snapshot_download("speechbrain/spkrec-ecapa-voxceleb", local_dir=SRC)``.

    python export_speaker_model.py SRC_DIR OUT.onnx

The graph takes ``wav`` float32 ``[1, n]`` mono 16 kHz in [-1, 1] and returns
``emb`` ``[1, 192]``. ``torch.stft`` does not export, so the front end's STFT is
a fixed DFT ``conv1d``; parity with SpeechBrain's own ``Fbank`` is checked before
saving.
"""

import sys

import numpy as np
import onnxruntime as ort
import torch
from speechbrain.lobes.features import Fbank
from speechbrain.lobes.models.ECAPA_TDNN import ECAPA_TDNN

N_FFT, HOP = 400, 160


class SpeakerNet(torch.nn.Module):
    def __init__(self, ecapa: torch.nn.Module, fbank: Fbank):
        super().__init__()
        win = torch.hamming_window(N_FFT)
        k = torch.arange(N_FFT // 2 + 1)[:, None] * torch.arange(N_FFT)[None] * 2 * np.pi / N_FFT
        self.register_buffer("re", (torch.cos(k) * win)[:, None, :].float())
        self.register_buffer("im", (-torch.sin(k) * win)[:, None, :].float())
        self.mel = fbank.compute_fbanks
        self.ecapa = ecapa

    def features(self, wav):
        x = torch.nn.functional.pad(wav[:, None, :], (N_FFT // 2, N_FFT // 2))
        re = torch.nn.functional.conv1d(x, self.re, stride=HOP)
        im = torch.nn.functional.conv1d(x, self.im, stride=HOP)
        return self.mel((re**2 + im**2).transpose(1, 2))

    def forward(self, wav):
        f = self.features(wav)
        return self.ecapa(f - f.mean(1, keepdim=True)).squeeze(1)


def main(src: str, out: str) -> None:
    fbank = Fbank(n_mels=80).eval()
    ecapa = ECAPA_TDNN(
        80,
        channels=[1024, 1024, 1024, 1024, 3072],
        kernel_sizes=[5, 3, 3, 3, 1],
        dilations=[1, 2, 3, 4, 1],
        attention_channels=128,
        lin_neurons=192,
    )
    ecapa.load_state_dict(torch.load(f"{src}/embedding_model.ckpt", map_location="cpu"))
    net = SpeakerNet(ecapa, fbank).eval().requires_grad_(False)

    w = torch.randn(1, 48000) * 0.1
    with torch.no_grad():
        diff = (fbank(w) - net.features(w)).abs().max().item()
    print(f"fbank parity: max abs diff {diff:.5f}")
    assert diff < 0.01, "front end diverges from SpeechBrain Fbank"

    torch.onnx.export(
        net, w, out, input_names=["wav"], output_names=["emb"],
        dynamic_axes={"wav": {1: "n"}}, opset_version=17,
    )  # fmt: skip
    session = ort.InferenceSession(out)
    for n in (16000, 80000):
        x = torch.randn(1, n) * 0.1
        a = session.run(None, {"wav": x.numpy()})[0].ravel()
        with torch.no_grad():
            b = net(x).numpy().ravel()
        cos = float(a @ b / np.linalg.norm(a) / np.linalg.norm(b))
        print(f"onnx vs torch, {n} samples: cos {cos:.5f}")
        assert cos > 0.999
    print(f"wrote {out}")


if __name__ == "__main__":
    main(*sys.argv[1:3])
