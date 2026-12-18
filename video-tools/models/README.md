YuNet face detection model (face_detection_yunet_2023mar.onnx)
Source: https://github.com/opencv/opencv_zoo (models/face_detection_yunet)
Author: Shiqi Yu. MIT License (see LICENSE in this directory).
Used by smart_reframe for subject-aware 9:16 cropping.

VitTracker object tracking model (object_tracking_vittrack_2023sep.onnx)
Source: https://github.com/opencv/opencv_zoo (models/object_tracking_vittrack)
Author: OpenCV Zoo contributors. Apache-2.0 License.
For track_object / smart_reframe follow mode / blur_region via
cv2.TrackerVit. The model is off by default: under the DNN graph engine of
opencv-python-headless 5.0.0 it gives zero boxes and a constant ~0.11 score
(measured). TrackerMIL is the engine in use. VIDEO_TOOLS_TRACKER=vit turns
this model on.

RNNoise voice denoise model (rnnoise-voice.rnnn)
Source: https://github.com/GregorR/rnnoise-models
("beguiling-drafter-2018-08-30": voice signal vs recording noise).
Upstream states the models are not creative work and not subject to
copyright (public domain). RNNoise itself is BSD-3.
Used by ffmpeg's arnndn for `denoise: "voice"` / enhance_audio voice preset.

MODNet portrait matting model (modnet.onnx)
Source: https://huggingface.co/Xenova/modnet (onnx/model.onnx).
It is the fp32 ONNX export of the official MODNet checkpoint
(https://github.com/ZHKKKe/MODNet).
Authors: Zhanghan Ke et al. Apache-2.0 License: the repository releases its
code, models and demos under it since 2022-01-28.
NOT in this directory in the repository. The image's build fetches it from
the asset archive. cutout.py checks its size and sha256 before it loads it.
Without the file, cut_out answers that the model is missing.
Used by edit_video cut_out (a person cut out of footage with no green screen).
