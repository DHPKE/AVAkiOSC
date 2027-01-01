/*
 * Lets Chromium use the video decoder of the RK3288 (ASUS Tinker Board). Loaded into Chromium only, with LD_PRELOAD.
 * Chromium has the code for this decoder, but some things between it, Mesa and the kernel do not fit together:
 *
 * 1. Chromium asks Mesa whether the graphics card knows NV12, the format of the decoded pictures, and gets a no. This
 *    is only about creating such pictures. Showing them works, and nothing else is needed. Without the yes, the
 *    graphics process of Chromium crashes at the first picture.
 * 2. Chromium also lists pictures that only wait to be shown among the reference pictures for H.264. The kernel driver
 *    (hantro) takes all of them as references, and videos with B-frames get smeared.
 * 3. Chromium only gets two more buffers for pictures than the video has reference pictures. The screen alone needs two
 *    or three at a time, so that pictures get lost at 60 per second, and now and then a video does not start at all.
 * 4. The H.265 decoder (rkvdec) gives green pictures and leaves the hardware in a state that needs a restart.
 *
 * Build: video/build.sh
 */
#define _GNU_SOURCE
#include <dlfcn.h>
#include <errno.h>
#include <stdarg.h>
#include <stdint.h>
#include <linux/videodev2.h>
#include <linux/v4l2-controls.h>

struct gbm_device;

int gbm_device_is_format_supported(struct gbm_device *device, uint32_t format, uint32_t usage)
{
	static int (*real)(struct gbm_device *, uint32_t, uint32_t);

	if (!real)
		real = dlsym(RTLD_NEXT, "gbm_device_is_format_supported");
	return (real && real(device, format, usage)) || format == V4L2_PIX_FMT_NV12;
}

static void keep_only_references(const struct v4l2_ext_controls *controls)
{
	for (uint32_t i = 0; i < controls->count; i++) {
		const struct v4l2_ext_control *control = &controls->controls[i];

		if (control->id != V4L2_CID_STATELESS_H264_DECODE_PARAMS ||
		    control->size != sizeof(struct v4l2_ctrl_h264_decode_params))
			continue;
		for (int n = 0; n < V4L2_H264_NUM_DPB_ENTRIES; n++) {
			struct v4l2_h264_dpb_entry *entry = &control->p_h264_decode_params->dpb[n];

			if (!(entry->flags & V4L2_H264_DPB_ENTRY_FLAG_ACTIVE))
				entry->flags = 0;
		}
	}
}

#define MORE_BUFFERS 4

typedef int (*ioctl_call)(int, unsigned long, void *);

static int video_ioctl(ioctl_call real, int fd, unsigned long request, void *data)
{
	if (!real) {
		errno = ENOSYS;
		return -1;
	}
	if (request == VIDIOC_S_EXT_CTRLS && data)
		keep_only_references(data);
	if (request == VIDIOC_REQBUFS && data) {
		struct v4l2_requestbuffers *buffers = data;

		/* 0 gives all of them back */
		if (buffers->count && buffers->memory == V4L2_MEMORY_MMAP &&
		    buffers->type == V4L2_BUF_TYPE_VIDEO_CAPTURE_MPLANE)
			buffers->count += MORE_BUFFERS;
	}

	int result = real(fd, request, data);

	/* It is the only format of its device: "no more formats" */
	if (request == VIDIOC_ENUM_FMT && !result && data &&
	    ((struct v4l2_fmtdesc *)data)->pixelformat == V4L2_PIX_FMT_HEVC_SLICE) {
		errno = EINVAL;
		return -1;
	}
	return result;
}

/* Programs with a 64-bit time_t, such as those of Ubuntu and Debian 13 for armhf, call the second one */
#define WRAP(name) \
int name(int fd, unsigned long request, ...) \
{ \
	static ioctl_call real; \
	va_list rest; \
	va_start(rest, request); \
	void *data = va_arg(rest, void *); \
	va_end(rest); \
	if (!real) \
		real = (ioctl_call)dlsym(RTLD_NEXT, #name); \
	return video_ioctl(real, fd, request, data); \
}

WRAP(ioctl)
WRAP(__ioctl_time64)
