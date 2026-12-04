/* MediaCodec 码流截获:把 queueInputBuffer 的输入数据发往宿主(裸码流,传输协议无关)。 */

Java.perform(function () {
    var MediaCodec = Java.use('android.media.MediaCodec');
    var Base64 = Java.use('android.util.Base64');

    MediaCodec.configure.overload(
        'android.media.MediaFormat', 'android.view.Surface', 'android.media.MediaCrypto', 'int'
    ).implementation = function (format, surface, crypto, flags) {
        try {
            var info = '' + format;
            send({ kind: 'config', info: info.substring(0, 300) });
        } catch (e) { send({ kind: 'err', msg: '' + e }); }
        return this.configure(format, surface, crypto, flags);
    };

    MediaCodec.queueInputBuffer.overload('int', 'int', 'int', 'long', 'int').implementation = function (index, offset, size, pts, flags) {
        try {
            if (size > 0) {
                var b = this.getInputBuffer(index);
                if (b) {
                    var take = Math.min(size, 400000);
                    b.position(offset);
                    var arr = Java.array('byte', new Array(take).fill(0));
                    b.get(arr);
                    var b64 = Base64.encodeToString(arr, 2);
                    send({ kind: 'frame', size: take, pts: '' + pts, flags: flags, b64: b64 });
                }
            }
        } catch (e) {
            send({ kind: 'err', msg: '' + e });
        }
        return this.queueInputBuffer(index, offset, size, pts, flags);
    };

    send({ kind: 'ready' });
});
