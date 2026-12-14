#include "../api.hpp"
#include "pcm_tcp_server.hpp"
#include "../third_party/json.hpp"
#include <windows.h>
#include <AK/AkWwiseSDKVersion.h>
#include <AK/SoundEngine/Common/AkMemoryMgr.h>
#include <AK/SoundEngine/Common/AkModule.h>
#include <AK/SoundEngine/Common/AkSoundEngine.h>
#include <AK/SoundEngine/Common/IAkStreamMgr.h>
#include <AK/MusicEngine/Common/AkMusicEngine.h>
#include <AK/Plugin/AkVorbisDecoderFactory.h>
#include <AK/Tools/Common/AkMonitorError.h>
#include "AkDefaultIOHookDeferred.h"
#include "plugins.hpp"
#include <atomic>
#include <iostream>
#include <string>
#include <thread>
#include <filesystem>
#include <stdexcept>
#include <mutex>
#include <cmath>
#include <vector>

static_assert(AK_WWISESDK_VERSION_MAJOR==2023 && AK_WWISESDK_VERSION_MINOR==1 &&
              AK_WWISESDK_VERSION_SUBMINOR==3 && AK_WWISESDK_VERSION_BUILD==8471,
              "Require 2023.1.3.8471");
namespace fs=std::filesystem;
namespace SE=AK::SoundEngine;
using Json=nlohmann::json;
static std::atomic_bool quit=false;
static bool extraMedia=false;

static BOOL WINAPI interrupt(DWORD type){
    if(type==CTRL_C_EVENT || type==CTRL_BREAK_EVENT){quit=true;return TRUE;}
    return FALSE;
}
static void check(AKRESULT r,const char* step){
    if(r!=AK_Success)
        throw std::runtime_error(std::string(step)+" AKRESULT="+std::to_string(int(r)));
}

class Engine {
    CAkDefaultIOHookDeferred io;
    bool memory=false,stream=false,device=false,sound=false,music=false;
    static constexpr AkGameObjectID emitter=1;
    std::mutex commands;
    pcm::PcmTcpServer pcmServer;
    std::string currentOutputKey="default";
    AkOutputDeviceID lanOutputId=AK_INVALID_OUTPUT_DEVICE_ID;
    bool captureRegistered=false;
    float currentGain=1.0f;

    static void onLanCapture(AkAudioBuffer& b,AkOutputDeviceID,void* cookie){
        auto* self=static_cast<Engine*>(cookie);
        if(!self)return;
        auto* data=static_cast<const float*>(b.GetInterleavedData());
        if(data && b.uValidFrames>0)
            self->pcmServer.pushInterleavedFloat(data,b.uValidFrames,b.NumChannels());
    }
    void unregisterLanCapture(){
        if(captureRegistered){
            SE::UnregisterCaptureCallback(onLanCapture,lanOutputId,this);
            captureRegistered=false;
            lanOutputId=AK_INVALID_OUTPUT_DEVICE_ID;
        }
    }
    Json lanStatusJson(){
        auto st=pcmServer.status();
        return {{"active",st.active},{"ip",st.ip},{"port",st.port},{"url",st.url},{"frames",st.frames}};
    }
public:
    void start(fs::path assets){
        auto high=assets/L"audiohigh", shared=assets/L"audio";
        if(!fs::is_directory(high/L"Media") || !fs::is_directory(shared/L"Media"))
            throw std::runtime_error("Expected audiohigh/Media and audio/Media under assets");
        AkMemSettings mem{};
        AK::MemoryMgr::GetDefaultSettings(mem);
        check(AK::MemoryMgr::Init(&mem),"MemoryMgr"); memory=true;
        AkStreamMgrSettings sm{};
        AK::StreamMgr::GetDefaultSettings(sm);
        if(!AK::StreamMgr::Create(sm)) throw std::runtime_error("StreamMgr");
        stream=true;
        AkDeviceSettings ds{};
        AK::StreamMgr::GetDefaultDeviceSettings(ds);
        check(io.Init(ds),"IO init");device=true;
        for(auto path:{shared,shared/L"Media",high,high/L"Media"}){
            auto base=path.wstring()+L"\\";
            check(io.AddBasePath(base.c_str()),"AddBasePath");
        }
        AkInitSettings cfg{};
        AkPlatformInitSettings platform{};
        SE::GetDefaultInitSettings(cfg);
        SE::GetDefaultPlatformInitSettings(platform);
        check(SE::Init(&cfg,&platform),"SoundEngine");sound=true;
        AkMusicSettings mc{};
        AK::MusicEngine::GetDefaultInitSettings(mc);
        check(AK::MusicEngine::Init(&mc),"MusicEngine");music=true;
        check(SE::RegisterGameObj(emitter,"Music"),"RegisterGameObj");
        check(SE::SetDefaultListeners(&emitter,1),"SetDefaultListeners");
        for(auto name:{"Init.bnk","card_streaming_00.bnk","card_structures_00.bnk","card_events_00.bnk"}){
            AkBankID bank{};
            check(SE::LoadBank(name,bank),name);
        }
        if(extraMedia){
            for(auto name:{"card_media_00.bnk","card_media_utility.bnk"}){
                AkBankID bank{};
                SE::LoadBank(name,bank);
            }
        }
    }
    Result apply(Command c){
        std::lock_guard<std::mutex> guard(commands);
        AKRESULT r=AK_Fail;
        AkPlayingID playing=AK_INVALID_PLAYING_ID;
        switch(c.op){
        case Op::Event:
            playing=SE::PostEvent(c.id,emitter);
            r=playing!=AK_INVALID_PLAYING_ID?AK_Success:AK_Fail;
            break;
        case Op::State:r=SE::SetState(c.id,c.state);break;
        case Op::Switch:r=SE::SetSwitch(c.id,c.state,emitter);break;
        case Op::Rtpc:r=SE::SetRTPCValue(c.id,c.value,AK_INVALID_GAME_OBJECT,350);break;
        case Op::Stop:SE::StopAll();r=AK_Success;break;
        case Op::Gain:
            currentGain=std::max(0.0f,std::min(2.0f,c.value));
            r=SE::SetGameObjectOutputBusVolume(emitter,AK_INVALID_GAME_OBJECT,currentGain);
            break;
        }
        return {r==AK_Success,uint32_t(r),playing};
    }
    std::string getDevicesJson(){
        std::lock_guard<std::mutex> guard(commands);
        Json list=Json::array();
        list.push_back({{"id","default"},{"mode","default"},{"device_id",0},{"is_default",true}});
        list.push_back({{"id","lan"},{"mode","lan"},{"device_id",0},{"is_default",false}});
        return Json({{"ok",true},{"current",currentOutputKey},{"devices",list},{"lan",lanStatusJson()}}).dump();
    }
    std::string setOutputJson(const std::string& body){
        std::lock_guard<std::mutex> guard(commands);
        std::string mode;
        try {
            auto j=Json::parse(body);
            mode=j.at("mode").get<std::string>();
        } catch(const std::exception&){
            return Json({{"ok",false},{"error","invalid output request"}}).dump();
        }
        unregisterLanCapture();
        if(mode=="lan"){
            auto st=pcmServer.start(8766);
            if(!st.active)
                return Json({{"ok",false},{"error","failed to bind PCM TCP port 8766"}}).dump();
            AkOutputSettings s("No_Output",0,AkChannelConfig(2,AK_SPEAKER_SETUP_STEREO));
            AkOutputDeviceID outId=AK_INVALID_OUTPUT_DEVICE_ID;
            AKRESULT r=SE::ReplaceOutput(s,0,&outId);
            if(r!=AK_Success){
                pcmServer.stop();
                return Json({{"ok",false},{"error","ReplaceOutput(No_Output) failed"},{"result",uint32_t(r)}}).dump();
            }
            if(outId==0 || outId==AK_INVALID_OUTPUT_DEVICE_ID)
                outId=SE::GetOutputID("No_Output",0);
            AKRESULT cr=AK_Fail;
            for(int attempt=0;attempt<25;++attempt){
                cr=SE::RegisterCaptureCallback(onLanCapture,outId,this);
                if(cr==AK_Success)break;
                std::this_thread::sleep_for(std::chrono::milliseconds(20));
            }
            if(cr!=AK_Success){
                pcmServer.stop();
                return Json({{"ok",false},{"error","RegisterCaptureCallback failed"},{"result",uint32_t(cr)}}).dump();
            }
            lanOutputId=outId;
            captureRegistered=true;
            currentOutputKey="lan";
            SE::SetGameObjectOutputBusVolume(emitter,AK_INVALID_GAME_OBJECT,currentGain);
            return Json({{"ok",true},{"current",currentOutputKey},{"lan",lanStatusJson()}}).dump();
        }
        pcmServer.stop();
        currentOutputKey="default";
        return Json({{"ok",true},{"current",currentOutputKey},{"lan",lanStatusJson()}}).dump();
    }
    ~Engine(){
        unregisterLanCapture();
        pcmServer.stop();
        if(sound){ SE::StopAll();SE::RenderAudio();SE::ClearBanks();SE::UnregisterAllGameObj(); }
        if(music) AK::MusicEngine::Term();
        if(sound) SE::Term();
        if(device) io.Term();
        if(stream) AK::IAkStreamMgr::Get()->Destroy();
        if(memory) AK::MemoryMgr::Term();
    }
};

int wmain(int argc,wchar_t** argv){
    try {
        SetConsoleCtrlHandler(interrupt,TRUE);
        extraMedia=argc>2 && std::wstring(argv[2])==L"--desktop";
        if(extraMedia){
            std::thread([]{
                std::string line;
                std::getline(std::cin,line);
                quit=true;
            }).detach();
        }
        Engine engine;
        engine.start(fs::absolute(argc>1?argv[1]:L"assets"));
        std::thread audio([]{
            while(!quit){
                auto next=std::chrono::steady_clock::now()+std::chrono::milliseconds(20);
                if(SE::RenderAudio()!=AK_Success){quit=true;}
                std::this_thread::sleep_until(next);
            }
        });
        ExtraHandlers extra{
            [&]{return engine.getDevicesJson();},
            [&](const std::string& body){return engine.setOutputJson(body);}
        };
        bool ok=serve([&](Command c){return engine.apply(c);},[]{return quit.load();},extra);
        quit=true;audio.join();
        return ok?0:1;
    } catch(const std::exception& e){std::cerr<<e.what()<<'\n';return 1;}
}
