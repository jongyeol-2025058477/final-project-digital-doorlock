cmake_minimum_required(VERSION 3.20)
project(doorlock_firmware_tests LANGUAGES CXX)

enable_testing()
add_executable(doorlock_test doorlock_test.cpp sketch.cpp)
target_include_directories(doorlock_test PRIVATE "${CMAKE_CURRENT_SOURCE_DIR}")
target_compile_features(doorlock_test PRIVATE cxx_std_11)

foreach(test_case IN ITEMS remote retries framing keypad multi_key disconnect)
  add_test(NAME "${test_case}" COMMAND doorlock_test "${test_case}")
endforeach()
