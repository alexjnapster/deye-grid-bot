#!/usr/bin/env python3
"""Configure the local Luma build without disabling Google components."""
import argparse, json, os, pathlib, re, shlex, shutil, subprocess, sys, time
root=pathlib.Path(__file__).resolve().parent.parent
p=argparse.ArgumentParser(description=__doc__)
p.add_argument('--adb',default=os.environ.get('ADB','adb'))
p.add_argument('--serial',default=os.environ.get('LUMA_DEVICE'))
p.add_argument('action',choices=['install','home','widgets','restore','status'])
args=p.parse_args()
adb=shutil.which(args.adb) or (args.adb if pathlib.Path(args.adb).is_file() else None)
if not adb:sys.exit('ADB not found; set ADB to Google Platform Tools.')
target=args.serial
if not target:
 result=subprocess.run([adb,'devices'],capture_output=True,text=True,check=True)
 devices=[l.split()[0] for l in result.stdout.splitlines()[1:] if len(l.split())>1 and l.split()[1]=='device']
 if len(devices)!=1:sys.exit('Select the already authorized Chromecast with --serial.')
 target=devices[0]
def shell(command):
 result=subprocess.run([adb,'-s',target,'shell',command],capture_output=True,text=True,timeout=30)
 text=(result.stdout+result.stderr).strip()
 if result.returncode or 'Exception' in text:raise RuntimeError(text.replace(target,'[private device]'))
 return text
PKG='dev.luma.tv.local'
SERVICE=PKG+'/'+PKG+'.SafeHomeService'
LISTENER=PKG+'/'+PKG+'.MediaListener'
PROJECTIVY='com.spocky.projengmenu/com.spocky.projengmenu.services.ProjectivyAccessibilityService'
state_path=root/'.local/home-state.json'
def services():
 value=shell('settings get secure enabled_accessibility_services')
 return [] if value in ('null','') else value.split(':')
def put_services(values):
 if values:shell('settings put secure enabled_accessibility_services '+shlex.quote(':'.join(dict.fromkeys(values))))
 else:shell('settings delete secure enabled_accessibility_services')
 shell('settings put secure accessibility_enabled '+('1' if values else '0'))
def save_state(state):
 state_path.parent.mkdir(parents=True,exist_ok=True,mode=0o700)
 state_path.write_text(json.dumps(state,indent=2));state_path.chmod(0o600)
def load_state():
 if not state_path.exists():save_state({'services':services(),'model':shell('getprop ro.product.device'),'listener_added':False})
 return json.loads(state_path.read_text())
def restore(state):
 current=[s for s in services() if s not in (SERVICE,PKG+'/.SafeHomeService')]
 for s in state['services']:
  pkg=s.split('/',1)[0]
  if s not in current and ('package:'+pkg) in shell('pm list packages '+shlex.quote(pkg)).splitlines():current.append(s)
 put_services(current)
 if state.get('listener_added'):shell('cmd notification disallow_listener '+LISTENER+' 0')
 shell('input keyevent 3')
try:
 if shell('getprop ro.product.device')!='sabrina':sys.exit('This local workflow is validated for the sabrina Chromecast only.')
 if args.action=='install':
  result=subprocess.run([adb,'-s',target,'install','-r',str(root/'dist/luma-tv.apk')],capture_output=True,text=True,timeout=90)
  if result.returncode or 'Success' not in result.stdout:raise RuntimeError((result.stdout+result.stderr).replace(target,'[private device]'))
  print('Luma TV Local installed. Stock launcher and setup services unchanged.')
 elif args.action=='home':
  state=load_state()
  if state['model']!='sabrina':sys.exit('Saved state belongs to a different model.')
  shell('am start -n '+PKG+'/.MainActivity --es luma.bridge enable')
  values=[s for s in services() if s not in (PROJECTIVY,SERVICE,PKG+'/.SafeHomeService')]
  put_services(values+[SERVICE])
  for _ in range(24):
   state_text=shell('dumpsys accessibility')
   if re.search(r'Bound services:.*?label=(?:Luma Home bridge|Кнопка «Дім» Luma)',state_text):break
   time.sleep(.25)
  else:
   restore(state);raise RuntimeError('Android did not bind the Home bridge; previous configuration restored.')
  shell('input keyevent 3')
  reached=False
  for _ in range(12):
   activities=shell('dumpsys activity activities')
   if re.search(r'topResumedActivity=.*?'+re.escape(PKG)+r'/',activities):reached=True;break
   time.sleep(.25)
  if not reached:
   restore(state);raise RuntimeError('Home bridge did not reach Luma; prior accessibility configuration restored.')
  print('Home bridge verified. Google TV Home and setupwraith remain enabled.')
 elif args.action=='widgets':
  state=load_state();old=shell('settings get secure enabled_notification_listeners')
  shell('pm grant '+PKG+' android.permission.READ_TV_LISTINGS')
  state['listener_added']=state.get('listener_added',False) or LISTENER not in old;save_state(state)
  shell('cmd notification allow_listener '+LISTENER+' 0')
  print('TV listings and media-session access enabled. Usage-history access unchanged.')
 elif args.action=='restore':
  if not state_path.exists():sys.exit('No local state record. Disable Luma Home bridge in Android Accessibility settings.')
  restore(load_state());print('Previous Home integration restored. Luma remains installed.')
 else:
  home=shell('cmd package resolve-activity --brief -a android.intent.action.MAIN -c android.intent.category.HOME').splitlines()[-1]
  print('Resolved Home:',home)
  print('Luma bridge listed:',SERVICE in services() or PKG+'/.SafeHomeService' in services())
except (RuntimeError,subprocess.TimeoutExpired) as exc:sys.exit(str(exc).replace(target,'[private device]'))
