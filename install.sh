#!/bin/bash

sudo apt install -y python3-aiohttp

# Create your local config from the template (config.ini is git-ignored, so pulls never overwrite it).
# With a config.py from an older version, delcheck.py converts that one on its first run instead.
[ -f config.ini ] || [ -f config.py ] || install -m 600 config.example.ini config.ini
