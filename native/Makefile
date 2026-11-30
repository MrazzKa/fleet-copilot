# Builds the telemetry detector as a shared library that fleet/telemetry.py loads with ctypes.
# Without it the server uses the pure-Python version of the same rules.
CXX ?= g++
CXXFLAGS ?= -O2 -std=c++17 -Wall -Wextra -fPIC

UNAME := $(shell uname -s)
ifeq ($(UNAME),Darwin)
  LIB = build/libfleettelemetry.dylib
else
  LIB = build/libfleettelemetry.so
endif

all: $(LIB)

$(LIB): telemetry.cpp
	mkdir -p build
	$(CXX) $(CXXFLAGS) -shared -o $@ $<

clean:
	rm -rf build

.PHONY: all clean
