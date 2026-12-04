
.PHONY: all build clean

all: build

build:
	sudo python3 builder/build.py
	sudo tar -cJf rootfs.tar.xz -C rootfs .
	sudo python3 installer/build_iso.py rootfs.tar.xz

clean:
	sudo rm -rf rootfs rootfs.tar.xz *.iso
	sudo find . -type d -name "__pycache__" -prune -exec rm -rf {} +
