import json
import math
from types import SimpleNamespace as NS
import unittest
from unittest.mock import Mock, patch

from solidworks_mcp import server, sw_inspect as sw


class CameraTests(unittest.TestCase):
    def setUp(self):
        self.identity = [1., 0., 0., 0., 1., 0., 0., 0., 1.]
        self.view = NS(HasPerspective=False, Orientation3=NS(ArrayData=self.identity+[0., 0., 0., 1., 0., 0., 0.]),
                       Scale2=1.987654321, Translation3=NS(ArrayData=[.123456789, -.02933, .000007]))
        mu = NS(CreateTransform=lambda a: NS(ArrayData=list(a.value)), CreateVector=lambda a: NS(ArrayData=list(a.value)))
        self.app = NS(GetMathUtility=lambda: mu)
        self.doc = NS(GetType=1, ActiveView=self.view, GraphicsRedraw2=Mock(spec=lambda:None), ViewZoomtofit2=Mock(spec=lambda:None),
                      ViewDisplayShadedwithedges=Mock(), ShowNamedView2=Mock())
        p = patch.object(sw, 'active_document', return_value=(self.app, self.doc));p.start(); self.addCleanup(p.stop)

    def capture(self):
        return sw.set_view({'view': 'current'})['data']['camera']

    def test_capture_roundtrips_through_mcp_without_implicit_fit_or_shading(self):
        cam=self.capture();self.assertAlmostEqual(cam['translation_mm'][0],123.456789)
        c,s=math.cos(.37),math.sin(.37); cam['rotation']=[c,s,0,-s,c,0,0,0,1];cam['scale']=2.12345678901234
        changed=sw.set_view({'camera':cam});self.assertTrue(changed['ok'],changed)
        self.assertEqual(json.loads(server.render(changed)[0].text)['data']['camera'], self.capture())
        self.assertEqual(self.capture()['rotation'],cam['rotation']);self.assertEqual(self.capture()['scale'],cam['scale'])
        self.doc.ShowNamedView2.assert_not_called(); self.doc.ViewZoomtofit2.assert_not_called();self.doc.ViewDisplayShadedwithedges.assert_not_called()

    def test_invalid_camera_or_mixed_requests_do_not_mutate_view(self):
        original=self.capture()
        for patch_cam in [{'scale':0}, {'scale':True}, {'rotation':[0]*9}, {'rotation':[-1]+self.identity[1:]},
                          {'translation_mm':[0,0,float('nan')]}, {'rotation':[1]*8}]:
            ans=sw.set_view({'camera':{**original,**patch_cam}});self.assertFalse(ans['ok'],ans);self.assertEqual(self.capture(),original)
        for args in [{'camera':original,'view':'front'},{'view':'current','zoom_to_fit':True}]:self.assertFalse(sw.set_view(args)['ok'])
        self.doc.GraphicsRedraw2.assert_not_called();self.doc.ShowNamedView2.assert_not_called()
        self.view.HasPerspective=True;self.assertFalse(sw.set_view({'view':'current'})['ok'])
        self.view.HasPerspective=False;self.doc.GetType=3;self.assertFalse(sw.set_view({'camera':original})['ok'])

    def test_restore_on_partial_apply_failure_and_keep_legacy_named_view(self):
        orig=self.capture();self.doc.GraphicsRedraw2.side_effect=[RuntimeError('redraw failed'),None]
        failed=sw.set_view({'camera':{**orig,'scale':0.75}});self.assertFalse(failed['ok']);self.assertEqual(self.capture(),orig)
        self.assertTrue(sw.set_view({'view':'front'})['ok']);self.doc.ShowNamedView2.assert_called_once_with('',1);self.doc.ViewZoomtofit2.assert_called_once()
