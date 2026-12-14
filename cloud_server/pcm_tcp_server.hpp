#pragma once
#include <winsock2.h>
#include <ws2tcpip.h>
#include <windows.h>
#include <algorithm>
#include <atomic>
#include <cstdint>
#include <memory>
#include <mutex>
#include <string>
#include <thread>
#include <vector>

namespace pcm {

struct ClientQueue {
    std::mutex mtx;
    std::vector<int16_t> samples;
    bool closed = false;
};

struct StreamStatus {
    bool active = false;
    std::string ip = "127.0.0.1";
    int port = 0;
    std::string url;
    uint64_t frames = 0;
};

class PcmTcpServer {
    std::mutex stateMtx_;
    SOCKET listenSock_ = INVALID_SOCKET;
    std::thread acceptThread_;
    bool active_ = false;
    int port_ = 0;
    std::atomic<uint64_t> capturedFrames_{0};

    std::mutex clientsMtx_;
    std::vector<std::shared_ptr<ClientQueue>> clients_;

    static int16_t floatTo16(float x) {
        if (x > 1.0f) x = 1.0f;
        else if (x < -1.0f) x = -1.0f;
        return static_cast<int16_t>(x * 32767.0f);
    }

    static void clientLoop(SOCKET cs, std::shared_ptr<ClientQueue> q) {
        int one = 1;
        setsockopt(cs, IPPROTO_TCP, TCP_NODELAY, reinterpret_cast<const char*>(&one), sizeof(one));
        std::vector<int16_t> local;
        while (true) {
            {
                std::lock_guard<std::mutex> lk(q->mtx);
                if (q->closed) break;
                if (!q->samples.empty()) local.swap(q->samples);
            }
            if (!local.empty()) {
                const char* ptr = reinterpret_cast<const char*>(local.data());
                int rem = static_cast<int>(local.size() * sizeof(int16_t));
                while (rem > 0) {
                    int sent = send(cs, ptr, rem, 0);
                    if (sent <= 0) {
                        std::lock_guard<std::mutex> lk(q->mtx);
                        q->closed = true;
                        closesocket(cs);
                        return;
                    }
                    ptr += sent;
                    rem -= sent;
                }
                local.clear();
            } else {
                Sleep(10);
            }
        }
        closesocket(cs);
    }

public:
    ~PcmTcpServer() { stop(); }

    void pushInterleavedFloat(const float* data, unsigned frames, unsigned channels) {
        if (!active_ || !data || frames == 0 || channels == 0) return;
        capturedFrames_.fetch_add(frames, std::memory_order_relaxed);
        std::lock_guard<std::mutex> clk(clientsMtx_);
        if (clients_.empty()) return;
        clients_.erase(
            std::remove_if(clients_.begin(), clients_.end(),
                [&](const std::shared_ptr<ClientQueue>& q) {
                    std::lock_guard<std::mutex> qlk(q->mtx);
                    if (q->closed) return true;
                    if (q->samples.size() > 192000) {
                        q->samples.erase(q->samples.begin(), q->samples.begin() + 96000);
                    }
                    for (unsigned i = 0; i < frames; ++i) {
                        float l = data[i * channels];
                        float r = channels >= 2 ? data[i * channels + 1] : l;
                        q->samples.push_back(floatTo16(l));
                        q->samples.push_back(floatTo16(r));
                    }
                    return false;
                }),
            clients_.end());
    }

    StreamStatus start(int port = 8766) {
        std::lock_guard<std::mutex> lk(stateMtx_);
        if (active_) return {true, "127.0.0.1", port_, "tcp://127.0.0.1:" + std::to_string(port_), capturedFrames_.load()};

        WSADATA wsa{};
        WSAStartup(MAKEWORD(2, 2), &wsa);

        SOCKET ls = socket(AF_INET, SOCK_STREAM, IPPROTO_TCP);
        if (ls == INVALID_SOCKET) return {false, "127.0.0.1", 0, "", 0};
        int yes = 1;
        setsockopt(ls, SOL_SOCKET, SO_REUSEADDR, reinterpret_cast<const char*>(&yes), sizeof(yes));

        sockaddr_in addr{};
        addr.sin_family = AF_INET;
        addr.sin_port = htons(static_cast<u_short>(port));
        inet_pton(AF_INET, "127.0.0.1", &addr.sin_addr);
        if (bind(ls, reinterpret_cast<const sockaddr*>(&addr), sizeof(addr)) != 0 || listen(ls, 8) != 0) {
            closesocket(ls);
            return {false, "127.0.0.1", 0, "", 0};
        }

        listenSock_ = ls;
        port_ = port;
        active_ = true;
        acceptThread_ = std::thread([this, ls] {
            while (active_) {
                SOCKET cs = accept(ls, nullptr, nullptr);
                if (cs == INVALID_SOCKET) break;
                auto q = std::make_shared<ClientQueue>();
                {
                    std::lock_guard<std::mutex> clk(clientsMtx_);
                    clients_.push_back(q);
                }
                std::thread(&PcmTcpServer::clientLoop, cs, q).detach();
            }
        });
        return {true, "127.0.0.1", port_, "tcp://127.0.0.1:" + std::to_string(port_), capturedFrames_.load()};
    }

    void stop() {
        SOCKET ls = INVALID_SOCKET;
        std::thread th;
        {
            std::lock_guard<std::mutex> lk(stateMtx_);
            if (!active_) return;
            active_ = false;
            port_ = 0;
            ls = listenSock_;
            listenSock_ = INVALID_SOCKET;
            th = std::move(acceptThread_);
        }
        if (ls != INVALID_SOCKET) closesocket(ls);
        if (th.joinable()) th.join();
        std::lock_guard<std::mutex> clk(clientsMtx_);
        for (auto& q : clients_) {
            std::lock_guard<std::mutex> qlk(q->mtx);
            q->closed = true;
        }
        clients_.clear();
    }

    StreamStatus status() {
        std::lock_guard<std::mutex> lk(stateMtx_);
        return {active_, "127.0.0.1", port_, active_ ? ("tcp://127.0.0.1:" + std::to_string(port_)) : "", capturedFrames_.load()};
    }
};

} // namespace pcm
