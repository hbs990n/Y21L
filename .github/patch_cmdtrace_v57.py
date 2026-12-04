#!/usr/bin/env python3
"""v57：CMD 模式全链路诊断日志。

目的：v56 切到 cmd 模式后 wbcolor 卡在 drm_crtc_commit_wait（flip_done 永不完成），
MDP 中断计数恒为 4（pp_done / vblank 中断一次都没来）。现有代码在成功路径上
没有任何日志，无法判断到底哪一环断了。本补丁在整条链路上加无条件 pr_info：

  1) mdp5_crtc_atomic_check: intf->mode / cmd_mode / pp_done_irqmask / vblank_irqmask
  2) mdp5_crtc_vblank_irq : 中断是否触发（flip 完成就靠它）
  3) mdp5_crtc_pp_done_irq: 中断是否触发
  4) mdp5_crtc_wait_for_pp_done: 等待耗时/超时
  5) mdp5_encoder_enable   : encoder 走 cmd 还是 video 分支
  6) mdp5_cmd_encoder_enable: 进入 + tearcheck enable 返回值

用法: python3 patch_cmdtrace_v57.py <内核树根>
安全: 锚点必须唯一，否则 FATAL。
"""
import os
import sys


def patch(path, old, new, tag):
    with open(path, "r", encoding="utf-8", errors="surrogateescape") as f:
        s = f.read()
    n = s.count(old)
    if n != 1:
        print("FAIL %s: anchor count=%d (expect 1)" % (tag, n))
        sys.exit(1)
    s = s.replace(old, new, 1)
    with open(path, "w", encoding="utf-8", errors="surrogateescape") as f:
        f.write(s)
    print("OK   %s" % tag)


def main():
    if len(sys.argv) != 2:
        sys.exit("usage: patch_cmdtrace_v57.py <kernel-tree>")
    root = sys.argv[1]
    crtc = os.path.join(root, "drivers/gpu/drm/msm/disp/mdp5/mdp5_crtc.c")
    enc = os.path.join(root, "drivers/gpu/drm/msm/disp/mdp5/mdp5_encoder.c")
    cmdenc = os.path.join(root, "drivers/gpu/drm/msm/disp/mdp5/mdp5_cmd_encoder.c")

    # 1) atomic_check: cmd_mode 判定结果
    old1 = ("\tif ((intf->type == INTF_DSI) &&\n"
            "\t    (intf->mode == MDP5_INTF_DSI_MODE_COMMAND)) {\n"
            "\t\tmdp5_cstate->pp_done_irqmask = lm2ppdone(pipeline->mixer);\n"
            "\t\tmdp5_cstate->cmd_mode = true;\n"
            "\t} else {\n"
            "\t\tmdp5_cstate->pp_done_irqmask = 0;\n"
            "\t\tmdp5_cstate->cmd_mode = false;\n"
            "\t}\n")
    new1 = old1 + (
        "\tpr_info(\"WB57 check: intf%d type=%d mode=%d cmd_mode=%d \"\n"
        "\t\t\"ppdone_mask=%#x vblank_mask=%#x\\n\",\n"
        "\t\tintf->num, intf->type, intf->mode, mdp5_cstate->cmd_mode,\n"
        "\t\tmdp5_cstate->pp_done_irqmask, mdp5_cstate->vblank_irqmask);\n")
    patch(crtc, old1, new1, "v57 check cmd_mode log")

    # 2) vblank irq: flip 完成靠它
    old2 = ("\tmdp_irq_unregister(&get_kms(crtc)->base, &mdp5_crtc->vblank);\n"
            "\n"
            "\tpending = atomic_xchg(&mdp5_crtc->pending, 0);\n")
    new2 = ("\tpr_info(\"WB57 vblank_irq: crtc=%s status=%#x\\n\",\n"
            "\t\tcrtc->name, irqstatus);\n"
            + old2)
    patch(crtc, old2, new2, "v57 vblank irq log")

    # 3) pp_done irq
    old3 = ("\tstruct mdp5_crtc *mdp5_crtc = container_of(irq, struct mdp5_crtc,\n"
            "\t\t\t\t\t\t\t\tpp_done);\n"
            "\n"
            "\tcomplete_all(&mdp5_crtc->pp_completion);\n")
    new3 = ("\tstruct mdp5_crtc *mdp5_crtc = container_of(irq, struct mdp5_crtc,\n"
            "\t\t\t\t\t\t\t\tpp_done);\n"
            "\n"
            "\tpr_info(\"WB57 pp_done_irq: crtc=%s status=%#x\\n\",\n"
            "\t\tmdp5_crtc->base.name, irqstatus);\n"
            "\tcomplete_all(&mdp5_crtc->pp_completion);\n")
    patch(crtc, old3, new3, "v57 pp_done irq log")

    # 4) wait_for_pp_done: 记录耗时
    old4 = ("\tret = wait_for_completion_timeout(&mdp5_crtc->pp_completion,\n"
            "\t\t\t\t\t\tmsecs_to_jiffies(50));\n"
            "\tif (ret == 0)\n")
    new4 = ("\tpr_info(\"WB57 wait_pp_done: enter crtc=%s\\n\", crtc->name);\n"
            "\tret = wait_for_completion_timeout(&mdp5_crtc->pp_completion,\n"
            "\t\t\t\t\t\tmsecs_to_jiffies(50));\n"
            "\tpr_info(\"WB57 wait_pp_done: done ret=%d\\n\", ret);\n"
            "\tif (ret == 0)\n")
    patch(crtc, old4, new4, "v57 wait_pp_done log")

    # 5) encoder enable: 走哪个分支
    old5 = ("\tmdp5_encoder_mode_set(encoder, &cstate->mode, &cstate->adjusted_mode);\n"
            "\n"
            "\tif (intf->mode == MDP5_INTF_DSI_MODE_COMMAND)\n"
            "\t\tmdp5_cmd_encoder_enable(encoder);\n"
            "\telse\n"
            "\t\tmdp5_vid_encoder_enable(encoder);\n")
    new5 = ("\tmdp5_encoder_mode_set(encoder, &cstate->mode, &cstate->adjusted_mode);\n"
            "\n"
            "\tpr_info(\"WB57 enc_enable: intf%d type=%d mode=%d (%s)\\n\",\n"
            "\t\tintf->num, intf->type, intf->mode,\n"
            "\t\tintf->mode == MDP5_INTF_DSI_MODE_COMMAND ? \"CMD\" : \"VIDEO\");\n"
            "\tif (intf->mode == MDP5_INTF_DSI_MODE_COMMAND)\n"
            "\t\tmdp5_cmd_encoder_enable(encoder);\n"
            "\telse\n"
            "\t\tmdp5_vid_encoder_enable(encoder);\n")
    patch(enc, old5, new5, "v57 encoder enable log")

    # 6) cmd encoder enable 入口
    old6 = ("void mdp5_cmd_encoder_enable(struct drm_encoder *encoder)\n"
            "{\n"
            "\tstruct mdp5_encoder *mdp5_cmd_enc = to_mdp5_encoder(encoder);\n")
    new6 = ("void mdp5_cmd_encoder_enable(struct drm_encoder *encoder)\n"
            "{\n"
            "\tstruct mdp5_encoder *mdp5_cmd_enc = to_mdp5_encoder(encoder);\n"
            "\tpr_info(\"WB57 cmd_enc_enable: enter (already_enabled=%d)\\n\",\n"
            "\t\tmdp5_cmd_enc->enabled);\n")
    patch(cmdenc, old6, new6, "v57 cmd encoder enable enter log")

    # 7) cmd encoder mode_set 入口（v56 只在早退点有日志，成功路径没有）
    old7 = ("void mdp5_cmd_encoder_mode_set(struct drm_encoder *encoder,\n"
            "\t\t\t       struct drm_display_mode *mode,\n"
            "\t\t\t       struct drm_display_mode *adjusted_mode)\n"
            "{\n"
            "\tmode = adjusted_mode;\n")
    new7 = ("void mdp5_cmd_encoder_mode_set(struct drm_encoder *encoder,\n"
            "\t\t\t       struct drm_display_mode *mode,\n"
            "\t\t\t       struct drm_display_mode *adjusted_mode)\n"
            "{\n"
            "\tmode = adjusted_mode;\n"
            "\tpr_info(\"WB57 cmd_enc_mode_set: hdisplay=%d vtotal=%d vrefresh=%d\\n\",\n"
            "\t\tmode->hdisplay, mode->vtotal, drm_mode_vrefresh(mode));\n")
    patch(cmdenc, old7, new7, "v57 cmd encoder mode_set log")

    print("ALL OK")


if __name__ == "__main__":
    main()
