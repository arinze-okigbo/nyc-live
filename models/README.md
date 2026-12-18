# models/

`yolo11n.onnx` is the Ultralytics YOLO11n detector (COCO, 640 px), exported to ONNX with
`ultralytics` 8.4.144 (`YOLO("yolo11n.pt").export(format="onnx", imgsz=640)`).
It lets the nyc-dash density sampler run on ONNX Runtime without torch.

- SHA-256: `2740fccea6de7fbf434d79d196d0e9211d9f26c7b465d539f38a2e3ac111c0ef`
- License: the weights are © Ultralytics and distributed under **AGPL-3.0**
  (https://github.com/ultralytics/ultralytics/blob/main/LICENSE), not under this repo's
  MIT license. nyc-vision already depends on `ultralytics` under the same terms.

Only counts and box statistics are kept from its output; frames are never written to disk.
