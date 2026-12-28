import flash.Lib;
import flash.display.*;
import flash.events.*;
import flash.media.*;
import flash.net.*;
import flash.system.Capabilities;
import flash.text.*;

/** Lettore MP4 minimo per il Flash 10.1 delle TV 2011. Compila: haxe -cp flash -main Lettore -swf static/lettore.swf -swf-version 10.1 -swf-header 960:540:25:000000 */
class Lettore {
	static inline var BARRA = 44;

	static function main() {
		var s = Lib.current.stage;
		s.scaleMode = StageScaleMode.NO_SCALE;
		s.align = StageAlign.TOP_LEFT;
		var video = new Video();
		video.smoothing = true;
		var comandi = new Sprite();
		var testo = new TextField();
		testo.defaultTextFormat = new TextFormat("_sans", 20, 0xFFFFFF);
		testo.selectable = testo.mouseEnabled = false;
		testo.autoSize = TextFieldAutoSize.LEFT;
		for (o in ([video, comandi, testo] : Array<DisplayObject>)) Lib.current.addChild(o);

		var durata = 0.0, largo = 16.0, alto = 9.0, stato = "carico";
		var rete = new NetConnection();
		rete.connect(null);
		var flusso = new NetStream(rete);
		flusso.bufferTime = 3;
		flusso.client = {
			onMetaData: function(m:Dynamic) {
				durata = m.duration;
				if (m.width > 0 && m.height > 0) { largo = m.width; alto = m.height; }
			},
			onPlayStatus: function(_:Dynamic) {}, onXMPData: function(_:Dynamic) {}, onCuePoint: function(_:Dynamic) {}
		};
		flusso.addEventListener(NetStatusEvent.NET_STATUS, function(e:NetStatusEvent) {
			var codice:String = e.info.code;
			stato = codice.split("NetStream.").join("");
		});
		flusso.addEventListener(AsyncErrorEvent.ASYNC_ERROR, function(_) {});
		flusso.addEventListener(IOErrorEvent.IO_ERROR, function(_) stato = "errore di rete");
		video.attachNetStream(flusso);
		flusso.play(Lib.current.loaderInfo.parameters.file);

		s.addEventListener(MouseEvent.CLICK, function(e:MouseEvent) {
			if (e.stageY < s.stageHeight - BARRA) flusso.togglePause();
			else if (e.stageX > s.stageWidth - 160)
				try s.displayState = s.displayState == StageDisplayState.NORMAL ? StageDisplayState.FULL_SCREEN : StageDisplayState.NORMAL
				catch (_:Dynamic) stato = "schermo intero non permesso";
			else if (durata > 0) flusso.seek(durata * e.stageX / (s.stageWidth - 160));
		});
		s.addEventListener(Event.ENTER_FRAME, function(_) {
			var w = s.stageWidth, h = s.stageHeight - BARRA, scala = Math.min(w / largo, h / alto);
			video.width = largo * scala;
			video.height = alto * scala;
			video.x = (w - video.width) / 2;
			video.y = (h - video.height) / 2;
			var g = comandi.graphics, binario = w - 160;
			g.clear();
			g.beginFill(0x24283B); g.drawRect(0, h, w, BARRA);
			if (durata > 0) { g.beginFill(0x3D59A1); g.drawRect(0, h, binario * Math.min(1, flusso.time / durata), BARRA); }
			g.beginFill(0x7AA2F7); g.drawRect(binario, h, 160, BARRA);
			testo.x = 10;
			testo.y = h + 8;
			// stato e versione di Flash restano visibili: servono a capire cosa succede sulla TV
			testo.text = orario(flusso.time) + " / " + orario(durata) + "   " + stato + "   Flash " + Capabilities.version;
			etichetta(comandi, binario, h);
		});
	}

	static var scritta:TextField;

	static function etichetta(dove:Sprite, x:Float, y:Float) {
		if (scritta == null) {
			scritta = new TextField();
			scritta.defaultTextFormat = new TextFormat("_sans", 18, 0x1A1B26, true);
			scritta.selectable = scritta.mouseEnabled = false;
			scritta.autoSize = TextFieldAutoSize.LEFT;
			scritta.text = "Schermo intero";
			dove.addChild(scritta);
		}
		scritta.x = x + 10;
		scritta.y = y + 10;
	}

	static function orario(t:Float) {
		var s = Std.int(t);
		return Std.int(s / 60) + ":" + (s % 60 < 10 ? "0" : "") + s % 60;
	}
}
