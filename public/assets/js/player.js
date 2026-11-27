(()=>{var audio=null;var currentEpisode=null;var _pendingEpisode=null;var _playBlocked=false;var _adMode=false;
const playbackSpeeds = [0.75, 1, 1.25, 1.5, 2];
const playbackSpeedKey = "vld_playback_speed";
let preferredRate = 1;
try {
  const storedRate = Number(localStorage.getItem(playbackSpeedKey));
  if (playbackSpeeds.includes(storedRate)) preferredRate = storedRate;
} catch {}

function applyPlaybackRate(rate) {
  if (!audio) return;
  audio.defaultPlaybackRate = rate;
  audio.playbackRate = rate;
}

function initPlayer(){audio=document.getElementById("audioEl");if(!audio){audio=document.createElement("audio");audio.id="audioEl";audio.preload="none";document.body.appendChild(audio);}
applyPlaybackRate(preferredRate);
var events=["play","pause","timeupdate","ended","loadedmetadata","durationchange","error"];events.forEach(function(evt){audio.addEventListener(evt,function(){window.dispatchEvent(new CustomEvent("playerevent",{detail:{type:evt,currentTime:audio.currentTime,duration:audio.duration||0,paused:audio.paused,episode:currentEpisode,error:audio.error,adMode:_adMode}}));});});audio.addEventListener("ended",function(){if(typeof window.WakeLock==="object"&&window.WakeLock.release){window.WakeLock.release();}
_playBlocked=false;});audio.addEventListener("play",function(){if(typeof window.WakeLock==="object"&&window.WakeLock.request){window.WakeLock.request();}});audio.addEventListener("pause",function(){if(typeof window.WakeLock==="object"&&window.WakeLock.release){window.WakeLock.release();}});document.addEventListener("visibilitychange",function(){if(document.visibilityState!=="visible")return;if(audio&&!audio.src&&currentEpisode){load(currentEpisode);}
if(!audio||!audio.src||!audio.paused){if(audio&&!audio.paused&&typeof window.WakeLock==="object"&&window.WakeLock.request){window.WakeLock.request();}
return;}
var dur=audio.duration;var atEnd=Number.isFinite(dur)&&dur>0&&audio.currentTime>=dur-0.35;if(_adMode||_playBlocked){play().catch(function(err){console.warn("[player] retry play bloqueado:",err);});return;}
if(!atEnd&&currentEpisode){play().catch(function(err){console.warn("[player] resume auto-paused ao voltar ao app:",err);});}
if(!audio.paused&&typeof window.WakeLock==="object"&&window.WakeLock.request){window.WakeLock.request();}});}
function resolveAudioUrl(url){if(!url)return"";if(url.startsWith("http://")||url.startsWith("https://")||url.startsWith("blob:"))return url;if(url.startsWith("./"))url=url.slice(1);if(!url.startsWith("/"))url="/"+url;try{return new URL(url,window.location.origin).href;}catch{return url;}}
function ensureAudio(){if(!audio||!document.body||!(document.body.contains||function(){return true;}).call(document.body,audio)){audio=document.getElementById("audioEl");if(!audio){audio=document.createElement("audio");audio.id="audioEl";audio.preload="none";try{document.body.appendChild(audio);}catch(e){}}}}
function load(episode){if(!episode||!episode.audio_url)return;if(document.prerendering){_pendingEpisode=episode;return;}
ensureAudio();_adMode=false;var sameEpisode=currentEpisode&&currentEpisode.id===episode.id;currentEpisode=episode;applyPlaybackRate(preferredRate);var src=resolveAudioUrl(episode.audio_url);if(!sameEpisode||audio.src!==src){audio.src=src;audio.load();}}
function updateMediaSession(){if(!navigator.mediaSession||!currentEpisode)return;try{var epArt=currentEpisode&&(currentEpisode.cover_url_abs||currentEpisode.cover_url||(currentEpisode.date?`${location.origin}/thumbnails/${currentEpisode.date}/ep_${currentEpisode.date}.webp`:null));var title=_adMode?"Patrocínio":(currentEpisode.title||`Edição ${currentEpisode.date}`);navigator.mediaSession.metadata=new MediaMetadata({title:title,artist:currentEpisode.type==="especial"?"Peter (Solo)":"Peter & Ricardo",album:currentEpisode.type==="especial"?"Brasil & Mundo":"Web Jornal",artwork:[...(epArt?[{src:epArt,sizes:"512x512",type:"image/webp"}]:[]),{src:"/icons/icon-192.png",sizes:"192x192",type:"image/png"},{src:"/icons/icon-512.png",sizes:"512x512",type:"image/png"}]});navigator.mediaSession.setActionHandler("play",function(){play();});navigator.mediaSession.setActionHandler("pause",function(){pause();});navigator.mediaSession.setActionHandler("seekbackward",function(details){skip(details.seekOffset||-15);});navigator.mediaSession.setActionHandler("seekforward",function(details){skip(details.seekOffset||15);});navigator.mediaSession.setActionHandler("nexttrack",function(){if(typeof window.handleAutoPlayNext==="function")window.handleAutoPlayNext();});}catch(err){console.warn("MediaSession initialization failed:",err);}}
function markPlayResult(ok,err){if(ok){_playBlocked=false;return true;}
if(err&&(err.name==="NotAllowedError"||/autoplay|interact with the document|user gesture|gesture/i.test(err.message||""))){_playBlocked=true;}
console.warn("audio.play notice:",(err&&err.message)||err);return false;}
function play(episode){if(episode){load(episode);}
updateMediaSession();if(!audio||!audio.src)return Promise.resolve(false);var p=audio.play();if(typeof window.WakeLock==="object"&&window.WakeLock.request){try{window.WakeLock.request();}catch(e){}}
if(p&&typeof p.then==="function"){return p.then(function(){return markPlayResult(true);},function(err){return markPlayResult(false,err);});}
_playBlocked=false;return Promise.resolve(true);}
function playUrl(url){if(!url)return Promise.resolve(false);ensureAudio();_adMode=true;applyPlaybackRate(1);var src=resolveAudioUrl(url);if(audio.src!==src){audio.src=src;audio.load();}
updateMediaSession();return play();}
function pause(){if(audio)audio.pause();}
function togglePlay(episode){if(!audio||!audio.src){if(episode){play(episode);}return;}
if(episode&&currentEpisode&&currentEpisode.id!==episode.id){play(episode);return;}
if(audio.paused){play();}else{pause();}}
function seek(percentage){if(!audio)return;var dur=audio.duration;if(Number.isFinite(dur)&&dur>0){var pct=Math.max(0,Math.min(100,Number(percentage)||0));audio.currentTime=(pct/100)*dur;}}
function skip(seconds){if(!audio)return;var dur=audio.duration;var cur=audio.currentTime||0;var delta=Number(seconds)||0;if(Number.isFinite(dur)&&dur>0){audio.currentTime=Math.max(0,Math.min(dur,cur+delta));}
else{audio.currentTime=Math.max(0,cur+delta);}}
function setPlaybackRate(rate) {
  rate = Number(rate);
  if (!playbackSpeeds.includes(rate)) return;
  preferredRate = rate;
  if (!_adMode) applyPlaybackRate(rate);
  try { localStorage.setItem(playbackSpeedKey, String(rate)); } catch {}
}
function nextPlaybackRate() {
  const index = playbackSpeeds.indexOf(preferredRate);
  setPlaybackRate(playbackSpeeds[(index + 1) % playbackSpeeds.length]);
  return preferredRate;
}
function getPlaybackRate(){return preferredRate;}
function getCurrentEpisode(){return currentEpisode;}
function getAudioState(){return{currentTime:audio?audio.currentTime:0,duration:audio?audio.duration:0,paused:audio?audio.paused:true,playbackRate:audio?audio.playbackRate:1.0,episode:currentEpisode,adMode:_adMode,playBlocked:_playBlocked};}
function setAdMode(on){_adMode=!!on;if(!_adMode)updateMediaSession();}
function isAdMode(){return _adMode;}
function isPlayBlocked(){return _playBlocked;}
if(document.readyState==="loading"){document.addEventListener("DOMContentLoaded",initPlayer);}
else{initPlayer();}
if(document.prerendering){document.addEventListener("prerenderingchange",function(){var ep=_pendingEpisode;_pendingEpisode=null;if(ep)load(ep);});}
window.PlayerManager={load:load,play:play,playUrl:playUrl,pause:pause,togglePlay:togglePlay,seek:seek,skip:skip,setPlaybackRate:setPlaybackRate,getPlaybackRate:getPlaybackRate,nextPlaybackRate:nextPlaybackRate,getCurrentEpisode:getCurrentEpisode,getAudioState:getAudioState,setAdMode:setAdMode,isAdMode:isAdMode,isPlayBlocked:isPlayBlocked};})();