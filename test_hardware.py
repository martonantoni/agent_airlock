import math
import unittest
from airlock_hardware import cpu_percent, gpu_percent, dedicated_bytes, GIB, Snapshot
from qwen_exchange import PersistentTransfer

class HardwareTests(unittest.TestCase):
    def test_cpu_uses_kernel_including_idle(self):
        self.assertEqual(cpu_percent((10, 20, 10), (40, 70, 60)), 70)
        self.assertEqual(cpu_percent((10, 20, 10), (20, 30, 10)), 0)
        self.assertEqual(cpu_percent((10, 20, 10), (10, 30, 20)), 100)

    def test_cpu_unavailable_or_reset(self):
        self.assertIsNone(cpu_percent(None, (1, 2, 3)))
        self.assertIsNone(cpu_percent((1, 2, 3), (1, 2, 3)))
        self.assertIsNone(cpu_percent((10, 20, 30), (1, 2, 3)))
        self.assertIsNone(cpu_percent((0, 0, 0), (10, 1, 1)))

    def test_gpu_combines_same_engine_not_different_engines(self):
        items = [
            ("pid_23_luid_0x0_0xA_phys_0_eng_1_engtype_Compute", 40),
            ("pid_44_luid_0x0_0xa_phys_0_eng_1_engtype_Compute", 35),
            ("pid_23_luid_0x0_0xA_phys_0_eng_0_engtype_3D", 60),
            ("pid_23_luid_0x0_0xB_phys_0_eng_1_engtype_Compute", 65),
        ]
        self.assertEqual(gpu_percent(items), 75)
        self.assertEqual(gpu_percent(items + [(items[0][0], 50)]), 100)
        self.assertEqual(gpu_percent([(items[0][0], 0)]), 0)

    def test_gpu_invalid_and_unavailable(self):
        name = "pid_23_luid_0x0_0xA_phys_0_eng_1_engtype_Compute"
        self.assertIsNone(gpu_percent([]))
        self.assertIsNone(gpu_percent([("other", 60), (name, math.nan), (name, -1)]))
        self.assertIsNone(Snapshot().gpu)

    def test_vram_adapter_level_no_double_count(self):
        self.assertEqual(dedicated_bytes([("luid_0x0_0xA_phys_0", 3*GIB),
                                         ("luid_0x0_0xa_phys_0", 3*GIB),
                                         ("luid_0x0_0xB_phys_0", 2*GIB)]), 5*GIB)
        self.assertEqual(dedicated_bytes([("luid_0x0_0xA_phys_0", 0)]), 0)
        self.assertIsNone(dedicated_bytes([("invalid", 100), ("luid_0x0_0xA_phys_0", math.inf)]))

    def test_worker_console_default_and_opt_in(self):
        self.assertFalse(PersistentTransfer().show_console)
        self.assertTrue(PersistentTransfer(True).show_console)

if __name__ == "__main__":
    unittest.main()
