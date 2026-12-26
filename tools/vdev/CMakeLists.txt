# Virtual devices: the shipped firmware compiled for the host, one executable
# per board. No ESP-IDF needed: a C++ compiler, CMake and Python 3.
#
# The board's source list, sdkconfig and Kconfig defaults are read from the
# firmware tree, so a driver added there is in the virtual device on the next
# build (or breaks it loudly). Nothing about a board is repeated here.
cmake_minimum_required(VERSION 3.18)  # file(CONFIGURE)
project(sticky_vdev C CXX)

option(VDEV_ASAN "AddressSanitizer + UBSan build" OFF)
if(NOT CMAKE_BUILD_TYPE)
  set(CMAKE_BUILD_TYPE RelWithDebInfo)  # -O2 -g
endif()
set(CMAKE_CXX_STANDARD 20)
set(CMAKE_CXX_EXTENSIONS ON)
set(CMAKE_C_STANDARD 11)
set(CMAKE_C_EXTENSIONS ON)

get_filename_component(REPO "${CMAKE_CURRENT_SOURCE_DIR}/../.." ABSOLUTE)
set(FW ${REPO}/firmware/main)
set(VENDOR ${REPO}/vendor/Sticky_dashboard_demo/components)
set(THIRD ${REPO}/tests/host/third_party)
set(BOARDS reterminal fnk0104s amoled18)

# Kconfig decides which boards exist: a fourth one must fail here, not be
# silently absent from virtual testing.
file(STRINGS ${FW}/Kconfig.projbuild _boards REGEX "^config TINY_BOARD_")
list(LENGTH _boards _n)
list(LENGTH BOARDS _want)
if(NOT _n EQUAL _want)
  message(FATAL_ERROR "Kconfig.projbuild lists ${_n} boards, tools/vdev knows ${_want}: ${_boards}")
endif()

# First `default` of one Kconfig symbol.
function(kconfig_default file name out)
  file(READ ${file} text)
  string(FIND "${text}" "config ${name}\n" at)
  if(at EQUAL -1)
    message(FATAL_ERROR "${name} not in ${file}")
  endif()
  string(SUBSTRING "${text}" ${at} -1 text)
  string(REGEX MATCH "\n[ \t]+default ([^\n]+)" _ "${text}")
  set(${out} "${CMAKE_MATCH_1}" PARENT_SCOPE)
endfunction()

# ---- headers standing in for ESP-IDF's ---------------------------------------
set(STUBS ${CMAKE_BINARY_DIR}/idf)
foreach(h
    driver/adc.h driver/gpio.h driver/i2c_master.h driver/i2s_pdm.h driver/i2s_std.h driver/ledc.h
    driver/sdmmc_host.h driver/sdspi_host.h driver/spi_master.h driver/uart.h driver/uart_vfs.h
    driver/usb_serial_jtag.h driver/usb_serial_jtag_vfs.h
    es8311_codec.h esp_app_desc.h esp_app_format.h esp_attr.h esp_check.h esp_codec_dev_defaults.h
    esp_crt_bundle.h esp_err.h esp_event.h esp_flash.h esp_heap_caps.h esp_intr_alloc.h esp_http_client.h
    esp_http_server.h esp_lcd_co5300.h esp_lcd_panel_io.h esp_lcd_panel_ops.h esp_lcd_st7796.h
    esp_log.h esp_mac.h esp_netif.h esp_netif_sntp.h esp_ota_ops.h esp_partition.h esp_psram.h
    esp_random.h esp_rom_caps.h esp_rom_crc.h esp_sleep.h esp_sntp.h esp_system.h esp_timer.h
    esp_vfs_fat.h esp_wifi.h esp_adc/adc_cali.h esp_adc/adc_cali_scheme.h esp_adc/adc_oneshot.h
    freertos/FreeRTOS.h freertos/event_groups.h freertos/idf_additions.h freertos/queue.h
    freertos/semphr.h freertos/task.h freertos/timers.h led_strip.h mbedtls/base64.h
    mbedtls/sha256.h nvs.h nvs_flash.h rom/tjpgd.h sdmmc_cmd.h soc/usb_serial_jtag_struct.h)
  file(CONFIGURE OUTPUT ${STUBS}/${h} CONTENT "#pragma once\n#include \"vdev_idf.h\"\n")
endforeach()

set(WRAP malloc calloc realloc free fopen opendir mkdir unlink rename stat time gettimeofday settimeofday)

foreach(board ${BOARDS})
  string(TOUPPER ${board} BOARD)
  set(GEN ${CMAKE_BINARY_DIR}/${board})

  # ---- sdkconfig.h from the board's own sdkconfig.defaults chain -------------
  set(sdk "")
  set(keys "CONFIG_TINY_BOARD_${BOARD}")
  set(CFG_CONFIG_TINY_BOARD_${BOARD} y)
  set(defaults ${REPO}/firmware/sdkconfig.defaults)
  if(EXISTS ${REPO}/firmware/sdkconfig.defaults.${board})
    list(APPEND defaults ${REPO}/firmware/sdkconfig.defaults.${board})
  endif()
  set_property(DIRECTORY APPEND PROPERTY CMAKE_CONFIGURE_DEPENDS ${defaults}
    ${FW}/CMakeLists.txt ${FW}/Kconfig.projbuild)
  foreach(f ${defaults})
    file(STRINGS ${f} lines REGEX "^CONFIG_")
    foreach(l ${lines})
      string(REGEX MATCH "^(CONFIG_[A-Z0-9_]+)=(.*)$" _ "${l}")
      list(APPEND keys ${CMAKE_MATCH_1})
      set(CFG_${CMAKE_MATCH_1} "${CMAKE_MATCH_2}")
      # A flash-size choice replaces the previous one.
      if(CMAKE_MATCH_1 STREQUAL "CONFIG_ESPTOOLPY_FLASHSIZE_16MB")
        set(CFG_CONFIG_ESPTOOLPY_FLASHSIZE_32MB n)
      endif()
    endforeach()
  endforeach()
  list(REMOVE_DUPLICATES keys)
  foreach(k ${keys})
    if(CFG_${k} STREQUAL "y")
      string(APPEND sdk "#define ${k} 1\n")
    elseif(NOT CFG_${k} STREQUAL "n")
      string(APPEND sdk "#define ${k} ${CFG_${k}}\n")
    endif()
    unset(CFG_${k})
  endforeach()
  string(APPEND sdk "#define CONFIG_SPIRAM_SPEED 80\n")
  kconfig_default(${FW}/Kconfig.projbuild TINY_DASHBOARD_URL v)
  string(APPEND sdk "#define CONFIG_TINY_DASHBOARD_URL ${v}\n")
  if(NOT board STREQUAL "reterminal")
    kconfig_default(${FW}/Kconfig.projbuild TINY_LCD_SPI_MHZ v)
    string(APPEND sdk "#define CONFIG_TINY_LCD_SPI_MHZ ${v}\n")
  endif()
  if(board STREQUAL "fnk0104s")
    kconfig_default(${FW}/Kconfig.projbuild TINY_STATUS_LED_BRIGHTNESS v)
    string(APPEND sdk "#define CONFIG_TINY_STATUS_LED 1\n#define CONFIG_TINY_STATUS_LED_BRIGHTNESS ${v}\n")
  endif()
  foreach(k BUTTON_PERIOD_TIME_MS BUTTON_DEBOUNCE_TICKS BUTTON_SHORT_PRESS_TIME_MS
            BUTTON_LONG_PRESS_TIME_MS BUTTON_LONG_PRESS_HOLD_SERIAL_TIME_MS)
    kconfig_default(${VENDOR}/button/Kconfig ${k} v)
    string(APPEND sdk "#define CONFIG_${k} ${v}\n")
  endforeach()
  file(CONFIGURE OUTPUT ${GEN}/sdkconfig.h CONTENT "#pragma once\n${sdk}" @ONLY)

  # ---- the board's sources, as firmware/main/CMakeLists.txt lists them --------
  execute_process(
    COMMAND ${CMAKE_COMMAND} -DFILE=${FW}/CMakeLists.txt -DBOARD=${BOARD}
            -P ${CMAKE_CURRENT_SOURCE_DIR}/sources.cmake
    OUTPUT_VARIABLE srcs RESULT_VARIABLE rc OUTPUT_STRIP_TRAILING_WHITESPACE)
  if(rc OR NOT srcs)
    message(FATAL_ERROR "cannot read the ${board} source list")
  endif()
  # NimBLE is not available on the host: src/net.cpp answers for these two.
  list(REMOVE_ITEM srcs tiny_ble.cpp tiny_beacon.cpp)
  list(TRANSFORM srcs PREPEND ${FW}/)

  set(vendor_srcs ${VENDOR}/button/iot_button.c ${VENDOR}/button/button_gpio.c)
  if(board STREQUAL "reterminal")
    list(APPEND vendor_srcs ${VENDOR}/seeed_epaper/epaper_panel.c ${VENDOR}/seeed_epaper/driver/ssd1677.c
      ${VENDOR}/seeed_epaper/driver/uc8179.c ${VENDOR}/gt911/gt911.cpp ${VENDOR}/bq27220/bq27220.cpp)
  endif()
  set(third_srcs ${THIRD}/cjson/cJSON.c ${THIRD}/qrcodegen/qrcodegen.c
    ${THIRD}/qrcodegen/esp_qrcode_main.c ${THIRD}/qrcodegen/esp_qrcode_wrapper.c)
  set(host_srcs src/main.cpp src/sched.cpp src/mem.cpp src/bus.cpp src/chips.cpp src/panel.cpp
    src/audio.cpp src/net.cpp src/sys.cpp)

  add_executable(vdev-${board} ${srcs} ${vendor_srcs} ${third_srcs} ${host_srcs})
  set_property(TARGET vdev-${board} PROPERTY RUNTIME_OUTPUT_DIRECTORY ${CMAKE_BINARY_DIR}/bin)
  target_include_directories(vdev-${board} PRIVATE ${GEN} ${CMAKE_CURRENT_SOURCE_DIR}/idf ${STUBS}
    ${CMAKE_CURRENT_SOURCE_DIR}/src ${FW} ${FW}/tiny ${THIRD}/cjson ${THIRD}/qrcodegen
    ${VENDOR}/button/include ${VENDOR}/button/interface ${VENDOR}/gt911/include
    ${VENDOR}/bq27220/include ${VENDOR}/bq27220 ${VENDOR}/seeed_epaper ${VENDOR}/debug_logging/include)
  foreach(s ${srcs})
    set_property(SOURCE ${s} PROPERTY COMPILE_OPTIONS
      -include ${CMAKE_CURRENT_SOURCE_DIR}/idf/console.h)
  endforeach()
  set_property(SOURCE ${vendor_srcs} ${third_srcs} PROPERTY COMPILE_OPTIONS -w -include stdlib.h
    -DBUTTON_VER_MAJOR=0 -DBUTTON_VER_MINOR=0 -DBUTTON_VER_PATCH=0)
  set_property(SOURCE ${host_srcs} PROPERTY COMPILE_OPTIONS -Wall -Wextra -Wno-missing-field-initializers)
  target_compile_options(vdev-${board} PRIVATE -fno-strict-aliasing)
  foreach(w ${WRAP})
    target_link_options(vdev-${board} PRIVATE -Wl,--wrap=${w})
  endforeach()
  if(VDEV_ASAN)
    target_compile_options(vdev-${board} PRIVATE -fsanitize=address,undefined -fno-sanitize-recover=undefined)
    target_link_options(vdev-${board} PRIVATE -fsanitize=address,undefined)
    # Known upstream bug: iot_button.c:235 reads one element past the long-press
    # callbacks while a button stays held. That is undefined behaviour, and it is
    # in the shipped firmware too. Vendor code is not edited here (AGENTS.md), so
    # this one file is built without AddressSanitizer to let the rest be checked:
    # a second address error in it would go unseen.
    set_property(SOURCE ${VENDOR}/button/iot_button.c APPEND PROPERTY COMPILE_OPTIONS -fno-sanitize=address)
  endif()

  # The same stamp generator the firmware build runs.
  add_custom_command(OUTPUT ${GEN}/tiny_commit.h.always
    COMMAND ${CMAKE_COMMAND} -DREPO_DIR=${FW} -DOUT=${GEN}/tiny_commit.h -P ${FW}/cmake/gen_commit.cmake
    BYPRODUCTS ${GEN}/tiny_commit.h)
  set_source_files_properties(${GEN}/tiny_commit.h.always PROPERTIES SYMBOLIC TRUE)
  add_custom_target(commit-${board} DEPENDS ${GEN}/tiny_commit.h.always)
  add_dependencies(vdev-${board} commit-${board})
endforeach()
