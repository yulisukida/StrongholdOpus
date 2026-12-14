cmake_minimum_required(VERSION 3.21)
project(AoE4CloudMusic LANGUAGES CXX)
set(CMAKE_CXX_STANDARD 17)
set(CMAKE_MSVC_RUNTIME_LIBRARY "MultiThreadedDLL")
add_compile_options(/utf-8 /bigobj /EHsc)
add_compile_definitions(NOMINMAX WIN32_LEAN_AND_MEAN _WIN32_WINNT=0x0A00)

add_library(cloud_api STATIC ../api.cpp)
target_include_directories(cloud_api PRIVATE ../third_party)
target_link_libraries(cloud_api PUBLIC ws2_32 crypt32)

set(WWISESDK "C:/Audiokinetic/Wwise2023.1.3.8471/SDK" CACHE PATH "Wwise SDK")
file(TO_CMAKE_PATH "${WWISESDK}" sdk)
set(samples "${sdk}/samples/SoundEngine")
set(libs "${sdk}/x64_vc170/Profile/lib")

file(GLOB io_sources "${samples}/Win32/AkDefaultIOHookDeferred.cpp"
    "${samples}/Common/AkFileLocationBase.cpp" "${samples}/Common/AkMultipleFileLocation.cpp"
    "${samples}/Common/AkGeneratedSoundBanksResolver.cpp" "${samples}/Common/AkDefaultLowLevelIODispatcher.cpp"
    "${samples}/Common/AkDefaultIOHookDeferredBase.cpp")

add_executable(wwise_cloud_wrapper cloud_main.cpp ${io_sources})
target_include_directories(wwise_cloud_wrapper PRIVATE "${sdk}/include" "${samples}/Win32" "${samples}/Common" "${samples}" "${CMAKE_CURRENT_BINARY_DIR}")
target_compile_definitions(wwise_cloud_wrapper PRIVATE UNICODE _UNICODE)
target_link_directories(wwise_cloud_wrapper PRIVATE "${libs}")
target_link_libraries(wwise_cloud_wrapper PRIVATE cloud_api AkSoundEngine AkMusicEngine AkStreamMgr AkMemoryMgr AkVorbisDecoder AkSpatialAudio CommunicationCentral iphlpapi winmm dsound dxguid ole32 uuid avrt)

set(registry "")
foreach(plugin AkParametricEQFX AkDelayFX AkCompressorFX AkRoomVerbFX AkMeterFX MasteringSuiteFX AkSilenceSource AkSineSource AkAudioInputSource)
  if(EXISTS "${libs}/${plugin}.lib" AND EXISTS "${sdk}/include/AK/Plugin/${plugin}Factory.h")
    string(APPEND registry "#include <AK/Plugin/${plugin}Factory.h>\n")
    target_link_libraries(wwise_cloud_wrapper PRIVATE ${plugin})
  endif()
endforeach()
file(WRITE "${CMAKE_CURRENT_BINARY_DIR}/plugins.hpp" "${registry}\n")
