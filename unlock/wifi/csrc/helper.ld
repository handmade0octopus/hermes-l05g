PHDRS { seg PT_LOAD FLAGS(5); }
ENTRY(_start)
SECTIONS {
  . = 0x10000 + SIZEOF_HEADERS;
  .text : { *(.text*) *(.rodata*) } :seg
  /DISCARD/ : { *(.comment) *(.note*) *(.eh_frame*) *(.eh_frame_hdr*) *(.data*) *(.bss*) *(.got*) *(.ARM.attributes) }
}
