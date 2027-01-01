#!/bin/sh
# Builds video-decoder.so for 32-bit ARM. Debian: apt install gcc-arm-linux-gnueabihf
set -e
cd "$(dirname "$0")"
arm-linux-gnueabihf-gcc -shared -fPIC -O2 -s -Wall -Wextra -Werror -Wl,-z,max-page-size=4096 -Wl,-z,relro,-z,now \
  -Wl,--build-id=none -o video-decoder.so video-decoder.c
