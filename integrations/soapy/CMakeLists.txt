# SPDX-License-Identifier: GPL-2.0-or-later
# Self-contained build of the pi5wifi SoapySDR module. Build outside the
# repository tree: cmake -S integrations/soapy -B ~/build/pi5-soapy
cmake_minimum_required(VERSION 3.16)
project(Pi5WiFiSoapy CXX)

set(CMAKE_CXX_STANDARD 17)
set(CMAKE_CXX_STANDARD_REQUIRED ON)

find_package(SoapySDR CONFIG REQUIRED)
find_package(Threads REQUIRED)

# Builds the module and installs it into SoapySDR's module directory for its ABI.
SOAPY_SDR_MODULE_UTIL(TARGET pi5wifiSupport SOURCES Pi5WiFiSoapy.cpp)

# Offline check, not installed: cmake --build <dir> --target check
add_executable(check_soapy EXCLUDE_FROM_ALL check_soapy.cpp)
target_link_libraries(check_soapy PRIVATE SoapySDR Threads::Threads)
add_custom_target(check COMMAND check_soapy $<TARGET_FILE:pi5wifiSupport>
                  DEPENDS check_soapy pi5wifiSupport)
