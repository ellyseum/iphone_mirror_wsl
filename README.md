# iphone_mirror_wsl

Headless AirPlay receiver pipeline for WSL2 + NVIDIA. iPhone screen
mirrors into OBS as a webcam-style source with **no window on the
Windows desktop**, so it can't leak into a screen-share or alt-tab
preview during a livestream or call.

Built on [UxPlay](https://github.com/FDH2/UxPlay) (AirPlay 2 receiver),
GStreamer (relay), and OBS Studio (consumer / virtual camera).

> Documentation lives in this README. The full polished form ships in
> a later commit — this skeleton is just enough to anchor the initial
> repo scaffold.
