#include <hip/hip_runtime.h>
#include <cstdio>
#include <cstring>
#include <stdexcept>

static void check(hipError_t result) {
    if (result != hipSuccess) throw std::runtime_error(hipGetErrorString(result));
}

__global__ void increment(int* value) { *value += 1; }

int main() {
    try {
        int count = 0;
        check(hipGetDeviceCount(&count));
        if (count != 1) throw std::runtime_error("Expected one visible GPU");
        check(hipSetDevice(0));
        hipDeviceProp_t properties{};
        check(hipGetDeviceProperties(&properties, 0));
        const char* arch = properties.gcnArchName;
        if (std::strncmp(arch, "gfx1201", 7) || (arch[7] && arch[7] != ':'))
            throw std::runtime_error("Expected gfx1201");
        int* device = nullptr;
        check(hipMalloc(&device, sizeof(int)));
        check(hipMemset(device, 0, sizeof(int)));
        hipLaunchKernelGGL(increment, dim3(1), dim3(1), 0, 0, device);
        check(hipGetLastError());
        check(hipDeviceSynchronize());
        int value = 0;
        check(hipMemcpy(&value, device, sizeof(int), hipMemcpyDeviceToHost));
        check(hipFree(device));
        if (value != 1) throw std::runtime_error("HIP kernel returned the wrong result");
        return 0;
    } catch (const std::exception& error) {
        std::fprintf(stderr, "HIP check failed: %s\n", error.what());
        return 1;
    }
}
