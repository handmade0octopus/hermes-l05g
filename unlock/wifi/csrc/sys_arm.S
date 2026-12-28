.syntax unified
.arm
.text
.align 2

.global sys7
@ int sys7(int nr, int a0, int a1, int a2, int a3, int a4, int a5)
sys7:
    push {r4, r5, r6, r7, r8, lr}
    sub sp, sp, #32
    str r0, [sp, #24]
    str r1, [sp, #0]
    str r2, [sp, #4]
    str r3, [sp, #8]
    ldr r8, [sp, #56]
    str r8, [sp, #12]
    ldr r8, [sp, #60]
    str r8, [sp, #16]
    ldr r8, [sp, #64]
    str r8, [sp, #20]
    ldr r7, [sp, #24]
    ldr r0, [sp, #0]
    ldr r1, [sp, #4]
    ldr r2, [sp, #8]
    ldr r3, [sp, #12]
    ldr r4, [sp, #16]
    ldr r5, [sp, #20]
    svc #0
    add sp, sp, #32
    pop {r4, r5, r6, r7, r8, pc}
