"""Isolated tests: no real Cadence tools, Drive folders or source projects."""
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch
import tkinter as tk
import ctypes
from ctypes.wintypes import RECT

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import sync_dialog as ui
import export


class ConfirmationTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.enterContext(patch.object(export.logging, 'basicConfig'))
        self.path = Path(temp.name)
        self.auto = self.path / '_Automation'
        self.lib = self.path / 'source' / 'LIB'
        self.lib.mkdir(parents=True)
        for sub in ('state','logs','staging'):
            (self.auto / sub).mkdir(parents=True)
        self.cfg = dict(project='Mock', source_lib=str(self.lib), sync_root=str(self.path),
                        automation_dir=str(self.auto), review=dict(revision=1),
                        stability_wait_seconds=0.01, publish_dir=str(self.path/'mirror'),
                        cadence_exe='NO_CADENCE', cadence_version='test', timeout_seconds=2)
        self.config = self.path / 'test.json'
        export.write_json(self.config, self.cfg)
        self.token = self.auto/'state/Mock.declined'
        self.out = self.path/'mirror/Mock/current/manifest.json'
        self.state = self.auto/'state/Mock.json'
        self.original = export.ROOT, export.AUTO
        export.ROOT, export.AUTO = self.path, self.auto
        self.ui = ui.Dialog.__new__(ui.Dialog)
        self.ui.confirmed = False

    def tearDown(self):
        export.ROOT, export.AUTO = self.original

    def test_skip_and_change(self):
        project = export.review.Project(self.cfg,self.auto,export.digest,export.invoke,export.write_json)
        state = {'sources': {}, 'review_sources': [i['inputs'] for i in project.scan()]}
        with patch.object(self.ui,'ask',return_value=False) as ask:
            self.assertFalse(self.ui.confirm_save(self.cfg,state))
            ask.assert_not_called()
            pad = self.lib/'x.pad'
            pad.write_bytes(b'a')
            self.assertFalse(self.ui.confirm_save(self.cfg,state))
            self.assertFalse(self.ui.confirm_save(self.cfg,state))
            self.assertEqual(ask.call_count, 1)
            pad.write_bytes(b'b')
            self.assertFalse(self.ui.confirm_save(self.cfg,state))
            self.assertEqual(ask.call_count, 2)
            self.assertFalse(self.out.exists())

    def test_end_to_end(self):
        export.write_json(self.state, {'sources':{'removed.pad':'hash'},'review_sources':[]})
        with patch.object(sys,'argv',['test','--config',str(self.config)]), patch.object(
                self.ui,'progress') as progress, patch.object(self.ui,'finish') as finish, patch.object(
                self.ui,'ask',return_value=False) as ask, patch.object(export,'invoke',side_effect=AssertionError):
            export.main(dialog=self.ui)
            self.assertFalse(self.out.exists())
            self.assertEqual(ask.call_count, 1)
            self.token.unlink()
            ask.return_value = True
            export.main(dialog=self.ui)
            self.assertTrue(self.out.exists())
            self.assertTrue(finish.call_args.args[0]['did_work'])
            self.assertEqual(progress.call_args.args[1:], (2,2))
            export.main(dialog=self.ui)
            self.assertEqual(ask.call_count, 2)

    def test_modules(self):
        self.assertEqual(ui.differences({},[{'module':'PCB'}],{'sources':{}}),'PCB')
        self.assertEqual(ui.differences({},[{'module':'SCH'}],{}),'原理图')

    def test_window(self):
        ctypes.windll.user32.SetProcessDPIAware()
        root = tk.Tk()
        root.attributes('-alpha',0)
        dialog = ui.Dialog(root)
        observed = []
        def check():
            observed.append(dialog.mode)
            a = RECT()
            ctypes.windll.user32.SystemParametersInfoW(48,0,ctypes.byref(a),0)
            observed.append(abs(root.winfo_rootx()+root.winfo_width()/2-(a.left+a.right)/2)<25)
            observed.append(abs(root.winfo_rooty()+root.winfo_height()/2-(a.top+a.bottom)/2)<60)
            dialog.close()
            observed.append(dialog.answer.get_nowait())
            dialog.events.put(('ask','Mock','PCB'))
        def accept():
            dialog.choose(True)
            dialog.confirmed = True
            observed.append(dialog.answer.get_nowait())
            dialog.progress('解析 PCB')
            dialog.progress('写入同步目录',12,20)
        def finish():
            observed.append(dialog.mode)
            observed.append(int(dialog.bar['value']))
            dialog.finish({'did_work':True,'total_updated':2,'manifest':{}})
        dialog.events.put(('ask','Mock','PCB'))
        root.after(300,check)
        root.after(580,accept)
        root.after(900,finish)
        root.after(5000,root.destroy)
        root.mainloop()
        self.assertEqual(observed,['ask',True,True,False,True,'working',12])
        self.assertEqual(dialog.mode,'end')


if __name__ == '__main__':
    unittest.main()
