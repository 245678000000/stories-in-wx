cmake_minimum_required(VERSION 3.20)

project(StoriesInWX LANGUAGES CXX)

set(CMAKE_CXX_STANDARD 17)
set(CMAKE_CXX_STANDARD_REQUIRED ON)
set(CMAKE_CXX_EXTENSIONS OFF)

# 静态链接 CRT（/MT），与 Microsoft.Web.WebView2 的 WebView2LoaderStatic.lib 保持严格一致，
# 同时让产出 exe 零 VC++ Redistributable 依赖。
set(CMAKE_MSVC_RUNTIME_LIBRARY "MultiThreaded$<$<CONFIG:Debug>:Debug>")

# 读取或接收版本号（格式 X.Y.Z）
set(SIWX_VERSION "5.13.0" CACHE STRING "Application semantic version (X.Y.Z)")
set(WEBVIEW2_NUGET_DIR "" CACHE PATH "Path to extracted Microsoft.Web.WebView2 NuGet package")
set(SIWX_ICON_PATH "${CMAKE_CURRENT_SOURCE_DIR}/../packaging/app.ico" CACHE FILEPATH "Path to Windows .ico file")

if(NOT WEBVIEW2_NUGET_DIR)
    message(FATAL_ERROR "WEBVIEW2_NUGET_DIR 未指定，请通过 build_win_app.ps1 或 -DWEBVIEW2_NUGET_DIR=<dir> 传入。")
endif()

set(SIWX_VERSION_MAJOR 5)
set(SIWX_VERSION_MINOR 13)
set(SIWX_VERSION_PATCH 0)
if(SIWX_VERSION MATCHES "^v?([0-9]+)\\.([0-9]+)\\.([0-9]+)")
    set(SIWX_VERSION_MAJOR "${CMAKE_MATCH_1}")
    set(SIWX_VERSION_MINOR "${CMAKE_MATCH_2}")
    set(SIWX_VERSION_PATCH "${CMAKE_MATCH_3}")
endif()
set(SIWX_VERSION_SHORT "${SIWX_VERSION_MAJOR}.${SIWX_VERSION_MINOR}.${SIWX_VERSION_PATCH}")
set(SIWX_VERSION_FULL "${SIWX_VERSION_SHORT}.0")

# 按架构匹配 WebView2LoaderStatic.lib
if(CMAKE_GENERATOR_PLATFORM STREQUAL "ARM64" OR CMAKE_SYSTEM_PROCESSOR MATCHES "ARM64|arm64")
    set(WEBVIEW2_ARCH "arm64")
elseif(CMAKE_SIZEOF_VOID_P EQUAL 4)
    set(WEBVIEW2_ARCH "x86")
else()
    set(WEBVIEW2_ARCH "x64")
endif()

set(WEBVIEW2_INCLUDE_DIR "${WEBVIEW2_NUGET_DIR}/build/native/include")
set(WEBVIEW2_STATIC_LIB "${WEBVIEW2_NUGET_DIR}/build/native/${WEBVIEW2_ARCH}/WebView2LoaderStatic.lib")

if(NOT EXISTS "${WEBVIEW2_INCLUDE_DIR}/WebView2.h")
    message(FATAL_ERROR "未找到 WebView2.h: ${WEBVIEW2_INCLUDE_DIR}/WebView2.h")
endif()
if(NOT EXISTS "${WEBVIEW2_STATIC_LIB}")
    message(FATAL_ERROR "未找到 WebView2LoaderStatic.lib: ${WEBVIEW2_STATIC_LIB}")
endif()

# 规范化图标路径为正斜杠，写入生成的头文件中供 resource.rc 与 main.cpp 共同引用
file(TO_CMAKE_PATH "${SIWX_ICON_PATH}" SIWX_ICON_CMAKE_PATH)
configure_file(
    "${CMAKE_CURRENT_SOURCE_DIR}/version_config.h.in"
    "${CMAKE_CURRENT_BINARY_DIR}/version_config.h"
    @ONLY
)

add_executable(StoriesInWX WIN32
    main.cpp
    resource.rc
    app.manifest
)

target_include_directories(StoriesInWX PRIVATE
    "${CMAKE_CURRENT_SOURCE_DIR}"
    "${CMAKE_CURRENT_BINARY_DIR}"
    "${WEBVIEW2_INCLUDE_DIR}"
)

target_compile_definitions(StoriesInWX PRIVATE
    UNICODE
    _UNICODE
    NOMINMAX
    WIN32_LEAN_AND_MEAN
)

if(MSVC)
    target_compile_options(StoriesInWX PRIVATE
        $<$<COMPILE_LANGUAGE:CXX>:/W4>
        $<$<COMPILE_LANGUAGE:CXX>:/utf-8>
        $<$<COMPILE_LANGUAGE:CXX>:/EHsc>
        $<$<COMPILE_LANGUAGE:CXX>:/permissive->
    )
    # 禁用链接器默认 UAC manifest，避免与显式加入的 app.manifest（含 trustInfo）冲突导致 mt.exe / CVT1100 报错
    target_link_options(StoriesInWX PRIVATE "/MANIFESTUAC:NO")
    # 确保 RC 编译器以 UTF-8 解析 resource.rc
    set_source_files_properties(resource.rc PROPERTIES COMPILE_OPTIONS "/c65001")
endif()

target_link_libraries(StoriesInWX PRIVATE
    "${WEBVIEW2_STATIC_LIB}"
    advapi32
    dwmapi
    gdi32
    ole32
    oleaut32
    shell32
    shlwapi
    user32
    uuid
    version
    winhttp
    ws2_32
)

set_target_properties(StoriesInWX PROPERTIES
    OUTPUT_NAME "StoriesInWX"
)
