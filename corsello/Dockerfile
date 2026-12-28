FROM python:3.13-slim-bookworm
RUN pip install --no-cache-dir av==19.1.0 onnxruntime==1.29.0 numpy==2.5.3 opencv-python-headless==5.0.0.93 paho-mqtt==2.2.0 websockets==15.0.1
ADD --checksum=sha256:427cc366d34e27ff7a03e2899b5e3671425c262ea2291f88bb942bc1cc70b0f7 https://github.com/Megvii-BaseDetection/YOLOX/releases/download/0.1.1rc0/yolox_tiny.onnx /app/modello.onnx
COPY *.py /app/
WORKDIR /app
CMD ["python", "-u", "main.py"]
