SECTIONS
{
  . = 0;
  .text : { *(.text*) }
  . = ALIGN(8);
  .rodata : { *(.rodata*) }
  . = ALIGN(8);
  .data : { *(.data*) }
  . = ALIGN(8);
  __bss_start = .;
  .bss : { *(.bss*) }
  __bss_end = .;
  /DISCARD/ : { *(.comment*) *(.note*) *(.ARM.attributes*) *(.eh_frame*) }
}
