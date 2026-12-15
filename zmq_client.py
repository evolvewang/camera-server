"""Preview local shared-memory frames. Use Q or Esc to exit."""
import cv2
import numpy as np

from camera_client import CameraClient


def preview(device_sn: str, streams: tuple[str, ...], timeout_ms: int) -> None:
    """Display copies so OpenCV may keep pixels after their lease is released."""
    with CameraClient() as client:
        if not device_sn:
            ready = [d.device_sn for d in client.list_devices() if d.state == "ready"]
            if len(ready) != 1:
                raise ValueError(f"就绪相机 {ready}，请填写 device_sn")
            device_sn = ready[0]
        with client.subscribe(device_sn, streams) as subscription:
            try:
                while True:
                    shot = subscription.receive(timeout_ms)
                    for name, frame in shot.frames.items():
                        image = frame.image
                        if name == "depth":
                            mm = image.astype(np.float32) * frame.depth_scale
                            image = cv2.applyColorMap(cv2.convertScaleAbs(mm, alpha=255 / 4000), cv2.COLORMAP_JET)
                        cv2.imshow(f"{device_sn}/{name}", image)
                    if cv2.waitKey(1) & 0xff in (27, ord("q"), ord("Q")):
                        break
            finally:
                cv2.destroyAllWindows()


if __name__ == "__main__":
    device_sn = ""
    streams = ("color", "depth")
    timeout_ms = 3000
    preview(device_sn, streams, timeout_ms)
