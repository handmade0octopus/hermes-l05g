
.global map_runs
.global pipe_scan

emit_run:
  push {r4, r5, r6, r7, lr}
  ldr ip, lit_cnt_addr
  ldr r4, [ip]
  ldr r5, lit_runs_addr
  cmp r4, #0
  beq write_new
  sub r6, r4, #1
  lsl r6, r6, #3
  add r6, r5, r6
  ldr r7, [r6, #4]
  cmp r7, r0
  bne write_new
  str r1, [r6, #4]
  b emit_done
write_new:
  cmp r4, #4096
  bge emit_done
  lsl r6, r4, #3
  add r6, r5, r6
  str r0, [r6]
  str r1, [r6, #4]
  add r4, r4, #1
  str r4, [ip]
emit_done:
  pop {r4, r5, r6, r7, pc}

map_runs:
  push {r4, r5, r6, r7, r8, lr}
  ldr ip, lit_cnt_addr
  mov r3, #0
  str r3, [ip]
  lsr r4, r0, #12
  lsl r4, r4, #12
  mov r5, r1

blk64_loop:
  cmp r4, r5
  bhs all_done
  add r6, r4, #0x10000
  cmp r6, r5
  movhi r6, r5

  mov r0, r4
  mov r1, r6
  sub r1, r1, r0
  ldr r2, lit_vec_addr
  mov r7, #219
  svc #0
  cmp r0, #0
  beq whole_mapped

  sub sp, sp, #8
  str r4, [sp]
inner4k_loop:
  ldr r0, [sp]
  cmp r0, r6
  bhs inner_done
  mov r1, #4096
  ldr r2, lit_vec_addr
  mov r7, #219
  svc #0
  cmp r0, #0
  bne inner_next
  ldr r0, [sp]
  add r1, r0, #4096
  bl emit_run
inner_next:
  ldr r0, [sp]
  add r0, r0, #4096
  str r0, [sp]
  b inner4k_loop
inner_done:
  add sp, sp, #8
  mov r4, r6
  b blk64_loop

whole_mapped:
  mov r0, r4
  mov r1, r6
  mov r4, r6
  bl emit_run
  b blk64_loop

all_done:
  ldr ip, lit_cnt_addr
  ldr r0, [ip]
  pop {r4, r5, r6, r7, r8, pc}

@ int pipe_scan(uint32_t* runs(r0), int nruns(r1), uint8_t* needle(r2), uint32_t nlen(r3),
@               uint32_t* out(sp), int max_out(sp+4))
pipe_scan:
  push {r4, r5, r6, r7, r8, r9, r10, r11, lr}
  sub sp, sp, #64
  str r0, [sp, #0]
  str r1, [sp, #4]
  str r2, [sp, #8]
  str r3, [sp, #12]
  ldr r6, [sp, #100]
  str r6, [sp, #16]
  ldr r6, [sp, #104]
  str r6, [sp, #20]
  ldr r6, lit_pipe_wr
  str r6, [sp, #24]
  ldr r6, lit_pipe_rd
  str r6, [sp, #28]
  ldr r6, lit_page_buf
  str r6, [sp, #32]
  mov r6, #0
  str r6, [sp, #36]
  str r6, [sp, #40]
  ldr r6, [r2]
  str r6, [sp, #48]

next_run:
  ldr r0, [sp, #40]
  ldr r1, [sp, #4]
  cmp r0, r1
  bge scan_all_done
  ldr r1, [sp, #0]
  lsl r0, r0, #3
  add r0, r1, r0
  ldr r2, [r0]
  ldr r3, [r0, #4]
  str r2, [sp, #44]
  str r3, [sp, #52]

page_loop:
  ldr r0, [sp, #44]
  ldr r1, [sp, #52]
  cmp r0, r1
  bge next_run_inc

  ldr r0, [sp, #24]
  ldr r1, [sp, #44]
  mov r2, #4096
  mov r7, #4
  svc #0
  cmp r0, #4096
  beq read_full_page

  cmp r0, #0
  ble page_skip
  ldr r1, [sp, #32]
  mov r2, r0
  ldr r0, [sp, #28]
  mov r7, #3
  svc #0
  b page_skip

read_full_page:
  ldr r0, [sp, #28]
  ldr r1, [sp, #32]
  mov r2, #4096
  mov r7, #3
  svc #0
  cmp r0, #4096
  bne page_skip

  ldr r4, [sp, #32]
  ldr r5, [sp, #32]
  add r5, r5, #4096
  ldr r7, [sp, #48]

scan_words:
  cmp r4, r5
  bhs page_skip
  ldr r8, [r4]
  cmp r8, r7
  bne word_next
  ldr r3, [sp, #12]
  cmp r3, #4
  bls pattern_match
  add r0, r4, r3
  cmp r0, r5
  bhi word_next
  add r1, r4, #4
  ldr r2, [sp, #8]
  add r2, r2, #4
  sub r3, r3, #4
cmp_bytes:
  ldrb r0, [r1]
  ldrb r9, [r2]
  cmp r0, r9
  bne word_next
  add r1, r1, #1
  add r2, r2, #1
  subs r3, r3, #1
  bne cmp_bytes

pattern_match:
  ldr r9, [sp, #16]
  ldr r10, [sp, #36]
  ldr r11, [sp, #20]
  cmp r10, r11
  bge scan_all_done
  ldr r1, [sp, #32]
  sub r8, r4, r1
  ldr r1, [sp, #44]
  add r8, r8, r1
  str r8, [r9, r10, lsl #2]
  add r10, r10, #1
  str r10, [sp, #36]

word_next:
  add r4, r4, #4
  b scan_words

page_skip:
  ldr r0, [sp, #44]
  add r0, r0, #4096
  str r0, [sp, #44]
  b page_loop

next_run_inc:
  ldr r0, [sp, #40]
  add r0, r0, #1
  str r0, [sp, #40]
  b next_run

scan_all_done:
  ldr r0, [sp, #36]
  add sp, sp, #64
  pop {r4, r5, r6, r7, r8, r9, r10, r11, pc}

.align 2
lit_cnt_addr: .word 0
lit_runs_addr: .word 0
lit_vec_addr: .word 0
lit_pipe_wr: .word 0
lit_pipe_rd: .word 0
lit_page_buf: .word 0
