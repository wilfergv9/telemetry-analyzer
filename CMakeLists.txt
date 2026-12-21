cmake_minimum_required(VERSION 3.20)
project(TelemetryAnalyzer VERSION 0.2.0 LANGUAGES CXX)

# Strict C++20 standard
set(CMAKE_CXX_STANDARD 20)
set(CMAKE_CXX_STANDARD_REQUIRED ON)
set(CMAKE_CXX_EXTENSIONS OFF)

# Strict warnings for clean and safe code
add_compile_options(-Wall -Wextra -Wpedantic)

# Shared core library for CLI and C++ unit tests
add_library(telemetry_core STATIC
    src/core/CPUMonitor.cpp
    src/core/MemoryMonitor.cpp
    src/core/TelemetryEngine.cpp
    src/core/CsvSessionWriter.cpp
    src/core/ProcessMonitor.cpp
    src/core/NvidiaGpuMonitor.cpp
    src/core/SysfsGpuMonitor.cpp
    src/core/SessionMetadata.cpp
    src/core/ProcessLauncher.cpp
)
target_include_directories(telemetry_core PUBLIC include)
target_compile_definitions(telemetry_core PUBLIC TELEMETRY_ENGINE_VERSION="${PROJECT_VERSION}")
# dlopen/dlsym for runtime loading of NVML (libnvidia-ml.so.1)
target_link_libraries(telemetry_core PUBLIC ${CMAKE_DL_LIBS})

# Main executable
add_executable(telemetry_engine src/main.cpp)
target_link_libraries(telemetry_engine PRIVATE telemetry_core)

enable_testing()
add_executable(telemetry_engine_tests tests/cpp/test_engine_and_writer.cpp)
target_link_libraries(telemetry_engine_tests PRIVATE telemetry_core)
add_dependencies(telemetry_engine_tests telemetry_engine)
target_compile_definitions(telemetry_engine_tests PRIVATE TELEMETRY_ENGINE_BINARY="$<TARGET_FILE:telemetry_engine>")
add_test(NAME telemetry_engine_tests COMMAND telemetry_engine_tests)



