// Production side-effect functions in isolated files/socket. Never Android ops.
#define _GNU_SOURCE
#include <assert.h>
#include <signal.h>
#include <sys/wait.h>
#include <limits.h>
static char target[PATH_MAX], backup[PATH_MAX], temporary[PATH_MAX];
#define LMW_DAEMON_TEST
#define LMW_DAEMON_INTEGRATION_TEST
#define LMW_LEGACY_APK target
#define LMW_LEGACY_BACKUP_APK backup
#define LMW_LEGACY_TMP_APK temporary
#define LMW_REQUEST_TIMEOUT_MS 150
#define LMW_CANDIDATE_TIMEOUT_MS 250
#include "../lmw_root_daemon.c"
static void put(const char *p, const char *text, int mode) {
    int fd = open(p, O_WRONLY|O_CREAT|O_TRUNC, mode); assert(fd >= 0);
    assert(write(fd,text,strlen(text))==(ssize_t)strlen(text)); close(fd);
    assert(chmod(p,mode)==0);
}
static void same(const char *p, const char *text) {
    char buf[128]={0}; int fd=open(p,O_RDONLY); assert(fd>=0);
    assert(read(fd,buf,sizeof(buf)-1)>=0); close(fd); assert(strcmp(buf,text)==0);
}
static int dial(const char *name) {
    int fd=socket(AF_UNIX,SOCK_STREAM,0); assert(fd>=0);
    struct sockaddr_un a={0}; a.sun_family=AF_UNIX; strcpy(a.sun_path+1,name);
    assert(connect(fd,(void*)&a,offsetof(struct sockaddr_un,sun_path)+1+strlen(name))==0);
    return fd;
}
int main(int argc,char **argv) {
    lmw_ignore_sigpipe();
    if(argc==3 && !strcmp(argv[1],"-candidate-probe")) {
        const char *mode=getenv("CANDIDATE_FAULT");
        if(!strcmp(mode,"nobind")) { sleep(10); return 0; }
        int server=lmw_bind_abstract(argv[2]); assert(server>=0);
        int fd=accept(server,NULL,NULL); assert(fd>=0);
        if(!strcmp(mode,"replyhang")) dprintf(fd,"ready daemon_euid=0 pkg=%s\n",LMW_PKG);
        sleep(10); return 0;
    }
    assert(argc==2);
    if (!strcmp(argv[1], "stage") || !strcmp(argv[1], "adoption")) {
        // Fresh process for each phase. Paths, pm and dumpsys are test-owned.
        assert(getenv("TEST_APK_DIR"));
        assert(chdir(getenv("TEST_APK_DIR")) == 0);
        strcpy(target, "live.apk");
        strcpy(backup, "backup");
        strcpy(temporary, "new");
        if (!strcmp(argv[1], "stage")) return !lmw_legacy_stage("incoming.apk");
        lmw_legacy_reconcile_run(lmw_legacy_package_adopted());
        return 0;
    }
    if(!strcmp(argv[1],"read")) {
        char name[64]; snprintf(name,sizeof(name),"lmw_rel_test_%ld",(long)getpid());
        int server=lmw_bind_abstract(name); assert(server>=0);
        pid_t child=fork(); assert(child>=0);
        if(!child) { lmw_serve(server); _exit(0); }
        int silent=dial(name), active=dial(name);
        assert(write(active,"PRO",3)==3); usleep(20000); assert(write(active,"BE\n",3)==3);
        char out[256]={0}; ssize_t n=read(active,out,sizeof(out)-1);
        kill(child,SIGKILL); waitpid(child,NULL,0); close(silent); close(active); close(server);
        assert(n>0 && strstr(out,"ready ")); return 0;
    }
    if(!strcmp(argv[1],"candidate")) {
        lmw_candidate_probe p=lmw_run_candidate_probe(argv[0]);
        assert(!p.ready); int status; assert(waitpid(-1,&status,WNOHANG)==-1 && errno==ECHILD);
        return 0;
    }
    char dir[PATH_MAX]; snprintf(dir,sizeof(dir),"%s/rel-c-XXXXXX",getenv("TMPDIR")?getenv("TMPDIR"):".");
    assert(mkdtemp(dir));
    snprintf(target,sizeof(target),"%s/live",dir); snprintf(backup,sizeof(backup),"%s/backup",dir);
    snprintf(temporary,sizeof(temporary),"%s/temp",dir);
    char candidate[PATH_MAX]; snprintf(candidate,sizeof(candidate),"%s/candidate",dir);
    if(!strcmp(argv[1],"rollback")) {
        put(target,"old-good",0751); put(candidate,"new",0755);
        int restored=0;
        assert(!lmw_daemon_apply_candidate(candidate,target,backup,"wrong-sha",&restored));
        assert(restored); same(target,"old-good"); struct stat st; assert(stat(target,&st)==0);
        assert((st.st_mode&0777)==0751); assert(access(target,X_OK)==0);
    } else {
        put(target,"A",0644); put(candidate,"B",0644); assert(lmw_legacy_stage(candidate));
        put(candidate,"C",0644); assert(!lmw_legacy_stage(candidate));
        same(target,"B"); same(backup,"A"); assert(lmw_legacy_rollback()); same(target,"A");
    }
    unlink(target); unlink(backup); unlink(temporary); unlink(candidate); rmdir(dir); return 0;
}
