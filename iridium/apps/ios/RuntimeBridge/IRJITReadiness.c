// SPDX-License-Identifier: AGPL-3.0-only
#include "IRJITReadiness.h"
#include "IRJITExecutionProbe.h"
#include "IRJITPrepare.h"
#include <libkern/OSCacheControl.h>
#include <mach/mach.h>
#include <string.h>
#include <TargetConditionals.h>

// Read on the verification worker immediately after each synchronous check.
static _Thread_local const char *stage;
const char *ir_jit_verification_stage(void) {
    return stage ? stage : "unavailable";
}

#if defined(__aarch64__) && !TARGET_OS_SIMULATOR
static bool record_probe(void *context, IRJITDiagnosticStage event, uint32_t pass,
                         int64_t value, int error) {
    (void)context;
    (void)pass;
    (void)error;
    switch (event) {
    case IR_JIT_GUARD_ENTER: stage = "probe-busy"; break;
    case IR_JIT_GUARD_DECLINED: stage = "signal-handler"; break;
    case IR_JIT_EXEC_ENTER: stage = "execute"; break;
    case IR_JIT_RECOVERED_SIGNAL: stage = "execution-fault"; break;
    case IR_JIT_EXEC_RETURN: stage = "return-value"; break;
    case IR_JIT_HANDLERS_RESTORED:
        if (!value) stage = "restore-handlers";
        break;
    default: break;
    }
    return true;
}
#endif

bool ir_jit_verification_blocked(void) {
    const char *reason = ir_jit_verification_stage();
    return !strcmp(reason, "probe-busy") || !strcmp(reason, "signal-handler") ||
           !strcmp(reason, "restore-handlers");
}

bool ir_jit_verify_aliases(void *rx, void *rw) {
    stage = "mapping";
#if defined(__aarch64__) && !TARGET_OS_SIMULATOR
    if (!rx || !rw || rx == rw) return false;
    uint32_t original[2], executable[2], code[] = {0xd2800540, 0xd65f03c0}; // return 42
    stage = "read-rw";
    vm_size_t size = 0;
    if (vm_read_overwrite(mach_task_self(), (vm_address_t)rw, sizeof original,
                          (vm_address_t)original, &size) != KERN_SUCCESS || size != sizeof original) return false;
    stage = "read-rx";
    if (vm_read_overwrite(mach_task_self(), (vm_address_t)rx, sizeof executable,
                          (vm_address_t)executable, &size) != KERN_SUCCESS || size != sizeof executable)
        return false;
    int expected = 42;
    if (!memcmp(executable, code, sizeof code)) { code[0] = 0xd28000e0; expected = 7; }
    stage = "write";
    if (vm_write(mach_task_self(), (vm_address_t)rw, (vm_offset_t)code, sizeof code) != KERN_SUCCESS)
        return false;
    sys_dcache_flush(rw, sizeof code);
    sys_icache_invalidate(rx, sizeof code);
    stage = "read-back";
    bool ran = vm_read_overwrite(mach_task_self(), (vm_address_t)rx, sizeof executable,
                                 (vm_address_t)executable, &size) == KERN_SUCCESS &&
        size == sizeof executable;
    if (ran) {
        stage = "alias-mismatch";
        ran = !memcmp(executable, code, sizeof code);
    }
    if (ran) {
        const IRJITDiagnosticSink sink = {NULL, record_probe};
        ran = ir_jit_probe_execute_diagnostic(rx, sizeof code, expected, &sink, 0);
    }
    bool restored = vm_write(mach_task_self(), (vm_address_t)rw, (vm_offset_t)original, sizeof original) == KERN_SUCCESS;
    if (restored) {
        sys_dcache_flush(rw, sizeof original);
        sys_icache_invalidate(rx, sizeof original);
    }
    if (!restored && strcmp(stage, "restore-handlers")) stage = "restore";
    else if (ran) stage = "passed";
    return ran && restored;
#else
    return false;
#endif
}

bool ir_jit_verify_console_memory(void) {
    stage = "no-free-region";
    return ir_jit_memory_verify(ir_jit_verify_aliases);
}
