// SPDX-License-Identifier: GPL-2.0-or-later
//
// SoapySDR receive-only driver for Raspberry Pi 5 BCM43455c0 continuous I/Q
// streams. It connects to a TCP source of IQFR v1 frames (see
// tools/frame_protocol.py for the format) and presents them as one fixed-LO,
// fixed-rate RX channel.
//
// Device arguments:
//   driver=pi5wifi            required, unless PI5WIFI_SOAPY_ARGS is set (see below)
//   host=127.0.0.1            IQFR v1 TCP source
//   port=9000
//   profile=2g4 | 5g2         2g4: 20 MHz / 24 at 2,412 MHz
//                             5g2: 20 MHz / 26 at 5,200 MHz
//   conjugate=true            apply conj(iq) so signals above the LO are on the right
//
// With PI5WIFI_SOAPY_ARGS set (for example "host=pi5.local,port=9000,profile=2g4"),
// general enumeration lists that one device, for applications that only offer
// discovered devices. Without it, only a request naming driver=pi5wifi is answered.
//
// Sequence gaps are reported once each as SOAPY_SDR_OVERFLOW. Frequency and
// sample-rate requests that differ from the profile are logged and ignored.

#include <SoapySDR/Device.hpp>
#include <SoapySDR/Formats.hpp>
#include <SoapySDR/Logger.hpp>
#include <SoapySDR/Registry.hpp>
#include <SoapySDR/Types.hpp>

#include <arpa/inet.h>
#include <netdb.h>
#include <netinet/in.h>
#include <netinet/tcp.h>
#include <poll.h>
#include <sys/socket.h>
#include <unistd.h>

#include <algorithm>
#include <array>
#include <chrono>
#include <cmath>
#include <cstdint>
#include <cstdlib>
#include <cstring>
#include <stdexcept>
#include <string>
#include <vector>

namespace {

constexpr std::size_t frameBytes = 4176;
constexpr std::size_t headerBytes = 80;
constexpr std::size_t samplesPerFrame = 1024;
constexpr std::uint32_t iqfrMagic = 0x49514652;

struct Profile {
    double rate;
    double lo;
};

Profile profileFor(const std::string &name)
{
    if (name == "2g4") return {20e6 / 24, 2412e6};
    if (name == "5g2") return {20e6 / 26, 5200e6};
    throw std::runtime_error("pi5wifi: profile must be 2g4 or 5g2, not '" + name + "'");
}

std::uint32_t le32(const unsigned char *p)
{
    return std::uint32_t(p[0]) | std::uint32_t(p[1]) << 8 | std::uint32_t(p[2]) << 16 |
           std::uint32_t(p[3]) << 24;
}

std::string argOr(const SoapySDR::Kwargs &args, const std::string &key, const std::string &fallback)
{
    auto it = args.find(key);
    return it == args.end() ? fallback : it->second;
}

class Pi5WiFi : public SoapySDR::Device {
public:
    explicit Pi5WiFi(const SoapySDR::Kwargs &args)
        : host_(argOr(args, "host", "127.0.0.1")),
          port_(argOr(args, "port", "9000")),
          profileName_(argOr(args, "profile", "2g4")),
          profile_(profileFor(profileName_)),
          conjugate_(argOr(args, "conjugate", "true") != "false")
    {
        SoapySDR::logf(SOAPY_SDR_INFO, "pi5wifi: %s:%s, profile %s (%.2f S/s at %.3f MHz), receive-only",
                       host_.c_str(), port_.c_str(), profileName_.c_str(), profile_.rate, profile_.lo / 1e6);
    }

    ~Pi5WiFi() override { disconnect(); }

    // Identification ------------------------------------------------------

    std::string getDriverKey() const override { return "pi5wifi"; }
    std::string getHardwareKey() const override { return "BCM43455c0"; }

    SoapySDR::Kwargs getHardwareInfo() const override
    {
        return {{"profile", profileName_}, {"source", host_ + ":" + port_}, {"format", "IQFR v1"}};
    }

    // Channels, antennas, gain ---------------------------------------------

    size_t getNumChannels(const int direction) const override { return direction == SOAPY_SDR_RX ? 1 : 0; }

    std::vector<std::string> listAntennas(const int, const size_t) const override { return {"RX"}; }
    std::string getAntenna(const int, const size_t) const override { return "RX"; }

    std::vector<std::string> listGains(const int, const size_t) const override { return {}; }

    // Frequency: fixed by the upstream capture ------------------------------

    std::vector<std::string> listFrequencies(const int, const size_t) const override { return {"RF"}; }

    void setFrequency(const int, const size_t, const std::string &, const double frequency,
                      const SoapySDR::Kwargs &) override
    {
        if (frequency != profile_.lo && !warnedFrequency_) {
            SoapySDR::logf(SOAPY_SDR_WARNING, "pi5wifi: LO is fixed at %.3f MHz; %.6f MHz ignored",
                           profile_.lo / 1e6, frequency / 1e6);
            warnedFrequency_ = true;
        }
    }

    double getFrequency(const int, const size_t, const std::string &) const override { return profile_.lo; }

    SoapySDR::RangeList getFrequencyRange(const int, const size_t, const std::string &) const override
    {
        return {SoapySDR::Range(profile_.lo, profile_.lo)};
    }

    // Sample rate: fixed by the upstream capture -----------------------------

    void setSampleRate(const int, const size_t, const double rate) override
    {
        if (std::abs(rate - profile_.rate) > 1.0 && !warnedRate_) {
            SoapySDR::logf(SOAPY_SDR_WARNING, "pi5wifi: sample rate is fixed at %.2f S/s; %.2f ignored",
                           profile_.rate, rate);
            warnedRate_ = true;
        }
    }

    double getSampleRate(const int, const size_t) const override { return profile_.rate; }
    std::vector<double> listSampleRates(const int, const size_t) const override { return {profile_.rate}; }
    SoapySDR::RangeList getSampleRateRange(const int, const size_t) const override
    {
        return {SoapySDR::Range(profile_.rate, profile_.rate)};
    }

    double getBandwidth(const int, const size_t) const override { return profile_.rate; }
    std::vector<double> listBandwidths(const int, const size_t) const override { return {profile_.rate}; }

    // Stream ----------------------------------------------------------------

    std::vector<std::string> getStreamFormats(const int, const size_t) const override
    {
        return {SOAPY_SDR_CS16, SOAPY_SDR_CF32};
    }

    std::string getNativeStreamFormat(const int, const size_t, double &fullScale) const override
    {
        fullScale = 32768.0;
        return SOAPY_SDR_CS16;
    }

    SoapySDR::Stream *setupStream(const int direction, const std::string &format,
                                  const std::vector<size_t> &channels, const SoapySDR::Kwargs &) override
    {
        if (direction != SOAPY_SDR_RX) throw std::runtime_error("pi5wifi: receive-only");
        if (channels.size() > 1 || (channels.size() == 1 && channels[0] != 0))
            throw std::runtime_error("pi5wifi: one channel only");
        if (format == SOAPY_SDR_CS16)
            cf32_ = false;
        else if (format == SOAPY_SDR_CF32)
            cf32_ = true;
        else
            throw std::runtime_error("pi5wifi: format must be CS16 or CF32");
        return reinterpret_cast<SoapySDR::Stream *>(this);
    }

    void closeStream(SoapySDR::Stream *) override { disconnect(); }

    size_t getStreamMTU(SoapySDR::Stream *) const override { return samplesPerFrame; }

    int activateStream(SoapySDR::Stream *, const int, const long long, const size_t) override
    {
        disconnect();
        addrinfo hints{};
        hints.ai_family = AF_UNSPEC;
        hints.ai_socktype = SOCK_STREAM;
        addrinfo *res = nullptr;
        if (getaddrinfo(host_.c_str(), port_.c_str(), &hints, &res) != 0) {
            SoapySDR::logf(SOAPY_SDR_ERROR, "pi5wifi: cannot resolve %s", host_.c_str());
            return SOAPY_SDR_STREAM_ERROR;
        }
        for (addrinfo *ai = res; ai != nullptr && fd_ < 0; ai = ai->ai_next) {
            int fd = ::socket(ai->ai_family, ai->ai_socktype, ai->ai_protocol);
            if (fd < 0) continue;
            if (::connect(fd, ai->ai_addr, ai->ai_addrlen) == 0)
                fd_ = fd;
            else
                ::close(fd);
        }
        freeaddrinfo(res);
        if (fd_ < 0) {
            SoapySDR::logf(SOAPY_SDR_ERROR, "pi5wifi: cannot connect to %s:%s", host_.c_str(), port_.c_str());
            return SOAPY_SDR_STREAM_ERROR;
        }
        filled_ = 0;
        consumed_ = samplesPerFrame;
        haveSequence_ = false;
        overflowPending_ = false;
        return 0;
    }

    int deactivateStream(SoapySDR::Stream *, const int, const long long) override
    {
        disconnect();
        return 0;
    }

    int readStream(SoapySDR::Stream *, void *const *buffs, const size_t numElems, int &flags,
                   long long &timeNs, const long timeoutUs) override
    {
        flags = 0;
        timeNs = 0;
        if (fd_ < 0) return SOAPY_SDR_STREAM_ERROR;
        if (consumed_ == samplesPerFrame) {
            int rc = nextFrame(timeoutUs);
            if (rc != 0) return rc;
        }
        if (overflowPending_) {
            overflowPending_ = false;
            return SOAPY_SDR_OVERFLOW;
        }
        size_t n = std::min(numElems, samplesPerFrame - consumed_);
        const unsigned char *src = frame_.data() + headerBytes + consumed_ * 4;
        for (size_t k = 0; k < n; ++k, src += 4) {
            auto i = std::int16_t(std::uint16_t(src[0] | src[1] << 8));
            auto q = std::int16_t(std::uint16_t(src[2] | src[3] << 8));
            if (conjugate_) q = std::int16_t(std::clamp(-int(q), -32768, 32767));
            if (cf32_) {
                auto *out = static_cast<float *>(buffs[0]);
                out[2 * k] = float(i) / 32768.0f;
                out[2 * k + 1] = float(q) / 32768.0f;
            } else {
                auto *out = static_cast<std::int16_t *>(buffs[0]);
                out[2 * k] = i;
                out[2 * k + 1] = q;
            }
        }
        consumed_ += n;
        return int(n);
    }

private:
    // Fill frame_ with the next complete IQFR v1 frame, keeping partial reads
    // across calls. Returns 0, SOAPY_SDR_TIMEOUT or SOAPY_SDR_STREAM_ERROR.
    int nextFrame(const long timeoutUs)
    {
        auto deadline = std::chrono::steady_clock::now() + std::chrono::microseconds(timeoutUs);
        while (filled_ < frameBytes) {
            auto left = std::chrono::duration_cast<std::chrono::milliseconds>(
                deadline - std::chrono::steady_clock::now()).count();
            pollfd pfd{fd_, POLLIN, 0};
            int ready = ::poll(&pfd, 1, int(std::max<long long>(left, 0)));
            if (ready == 0) return SOAPY_SDR_TIMEOUT;
            if (ready < 0) return SOAPY_SDR_STREAM_ERROR;
            ssize_t got = ::recv(fd_, frame_.data() + filled_, frameBytes - filled_, 0);
            if (got <= 0) {
                SoapySDR::log(SOAPY_SDR_ERROR, "pi5wifi: upstream closed");
                disconnect();
                return SOAPY_SDR_STREAM_ERROR;
            }
            filled_ += size_t(got);
        }
        filled_ = 0;
        const unsigned char *h = frame_.data();
        if (le32(h) != iqfrMagic || le32(h + 4) != 1 || le32(h + 8) != frameBytes || le32(h + 12) != 1) {
            SoapySDR::log(SOAPY_SDR_ERROR, "pi5wifi: not an IQFR v1 data frame; stream out of step");
            disconnect();
            return SOAPY_SDR_STREAM_ERROR;
        }
        std::uint32_t sequence = le32(h + 16);
        if (haveSequence_ && sequence != lastSequence_ + 1) {
            ++gaps_;
            overflowPending_ = true;
            SoapySDR::logf(SOAPY_SDR_WARNING, "pi5wifi: sequence gap %u -> %u (gaps so far: %u)",
                           lastSequence_, sequence, gaps_);
        }
        lastSequence_ = sequence;
        haveSequence_ = true;
        consumed_ = 0;
        return 0;
    }

    void disconnect()
    {
        if (fd_ >= 0) {
            ::close(fd_);
            fd_ = -1;
        }
    }

    const std::string host_;
    const std::string port_;
    const std::string profileName_;
    const Profile profile_;
    const bool conjugate_;
    bool cf32_ = false;
    bool warnedFrequency_ = false;
    bool warnedRate_ = false;
    int fd_ = -1;
    std::array<unsigned char, frameBytes> frame_{};
    size_t filled_ = 0;
    size_t consumed_ = samplesPerFrame;
    bool haveSequence_ = false;
    bool overflowPending_ = false;
    std::uint32_t lastSequence_ = 0;
    unsigned gaps_ = 0;
};

// Discovery answers when asked for this driver by name. General enumeration
// (no driver given) lists a device only when PI5WIFI_SOAPY_ARGS is set, for
// applications that cannot take device arguments by hand. Discovery itself
// never touches the network.
SoapySDR::KwargsList findPi5WiFi(const SoapySDR::Kwargs &args)
{
    SoapySDR::Kwargs result;
    auto driver = args.find("driver");
    if (driver != args.end()) {
        if (driver->second != "pi5wifi") return {};
        result = args;
    } else {
        const char *env = std::getenv("PI5WIFI_SOAPY_ARGS");
        if (env == nullptr || *env == '\0') return {};
        result = SoapySDR::KwargsFromString(env);
        result["driver"] = "pi5wifi";
    }
    result["host"] = argOr(result, "host", "127.0.0.1");
    result["port"] = argOr(result, "port", "9000");
    result["profile"] = argOr(result, "profile", "2g4");
    result["label"] = "Pi 5 Wi-Fi SDR (" + result["profile"] + ") " + result["host"] + ":" + result["port"];
    return {result};
}

SoapySDR::Device *makePi5WiFi(const SoapySDR::Kwargs &args) { return new Pi5WiFi(args); }

SoapySDR::Registry registerPi5WiFi("pi5wifi", &findPi5WiFi, &makePi5WiFi, SOAPY_SDR_ABI_VERSION);

}  // namespace
